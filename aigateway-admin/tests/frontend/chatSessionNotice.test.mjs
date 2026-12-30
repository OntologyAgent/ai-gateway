import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

// 议题 #230：对话上下文裁剪与有效期重置提示的前端接线与取数行为。
const testDir = dirname(fileURLToPath(import.meta.url));
const sourceRoot = join(testDir, "..", "..", "src");
const panelSource = readFileSync(join(sourceRoot, "components/app/AgentPanel.tsx"), "utf8");
const chatSource = readFileSync(join(sourceRoot, "lib/chat.ts"), "utf8");

// chat.ts 顶部读取 Vite 的 import.meta.env；复制到临时文件替换成空字符串后按 ESM 导入，测试真实取数行为。
async function loadChatModule() {
  const dir = mkdtempSync(join(tmpdir(), "agw-issue230-chat-"));
  const target = join(dir, "chat.ts");
  const source = chatSource.replace(/import\.meta\.env\.VITE_ADMIN_API_BASE/g, '""');
  writeFileSync(target, source);
  try {
    return await import(pathToFileURL(target).href);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

async function withFetch(handler, run) {
  const original = globalThis.fetch;
  globalThis.fetch = handler;
  try {
    return await run();
  } finally {
    globalThis.fetch = original;
  }
}

function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

test("AC-1/AC-2 fetchConversation 返回 messages/truncated/reset 且 404 或失败按空历史处理", async () => {
  const { fetchConversation } = await loadChatModule();

  const ok = await withFetch(
    async () =>
      jsonResponse({
        conversation_id: "conv_1",
        messages: [{ role: "user", content: "问" }],
        truncated: true,
        reset: true,
      }),
    () => fetchConversation("conv_1")
  );
  assert.equal(typeof ok, "object");
  assert.deepEqual(ok.messages, [{ role: "user", content: "问" }]);
  assert.equal(ok.truncated, true);
  assert.equal(ok.reset, true);

  const legacy = await withFetch(
    async () => jsonResponse({ conversation_id: "conv_2", messages: [{ role: "assistant", content: "答" }] }),
    () => fetchConversation("conv_2")
  );
  assert.deepEqual(legacy.messages, [{ role: "assistant", content: "答" }]);
  assert.equal(legacy.truncated, false);
  assert.equal(legacy.reset, false);

  for (const [label, makeResponse] of [
    ["404", async () => jsonResponse({ error: "conversation_not_found" }, 404)],
    ["500", async () => new Response("boom", { status: 500 })],
  ]) {
    const empty = await withFetch(makeResponse, () => fetchConversation("conv_missing"));
    assert.deepEqual(empty.messages, [], `取回失败（${label}）按空历史处理`);
    assert.equal(empty.truncated, false, `取回失败（${label}）不误报裁剪`);
    assert.equal(empty.reset, false, `取回失败（${label}）不误报重置`);
  }
});

test("AC-1 对话面板裁剪提示含保留条数并读取 history_limit，旧底部裁剪文案已移除", () => {
  assert.match(panelSource, /已省略更早内容，仅保留最近/);
  assert.match(panelSource, /条消息作为上下文/);
  assert.match(panelSource, /history_limit/);
  assert.match(panelSource, /几轮/);
  assert.doesNotMatch(panelSource, /上下文太长，已只保留最近几轮/);
  assert.doesNotMatch(panelSource, /setNotice\([^)]*已省略更早内容/);
  assert.doesNotMatch(panelSource, /event\.data\.truncated === true\)\s*setNotice/);
  // 提示位于消息区滚动容器之前的常驻状态条，不在底部 notice 里。
  const noticePos = panelSource.indexOf("已省略更早内容");
  const scrollPos = panelSource.indexOf("overflow-auto p-4.5");
  assert.ok(noticePos >= 0 && scrollPos >= 0, "缺少裁剪提示文案或消息区滚动容器");
  assert.ok(noticePos < scrollPos, "裁剪提示应位于消息区滚动容器上方");
});

test("AC-2 对话面板重置提示文案、读取 done.reset 与刷新取回的 reset/truncated", () => {
  assert.match(panelSource, /上下文已重置，已开始新会话，之前的内容不再发送给模型/);
  assert.match(panelSource, /event\.data\.reset/);
  assert.match(panelSource, /event\.data\.truncated/);
  assert.doesNotMatch(panelSource, /setNotice\([^)]*上下文已重置/);
  // 刷新取回后按返回的会话状态设置裁剪与重置提示。
  const fetchCall = panelSource.indexOf("fetchConversation(");
  assert.ok(fetchCall >= 0, "对话面板未调用 fetchConversation");
  const refreshEnd = panelSource.indexOf("}, []);", fetchCall);
  const refreshBlock = panelSource.slice(fetchCall, refreshEnd > fetchCall ? refreshEnd : fetchCall + 900);
  assert.match(refreshBlock, /truncated/);
  assert.match(refreshBlock, /reset/);
});
