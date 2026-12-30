import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// 议题 #227：对话流式回答、停止保留部分回答与收尾回归（前端组件接线断言）。
// 实现契约：AgentPanel.tsx 的 postChat 事件回调须先处理 conversation_id、再在停止后忽略后续事件；
// 未配置密钥时输入与发送不因 !configured 禁用，保留未配置徽标与横幅。
const panel = readFileSync(new URL("../../src/components/app/AgentPanel.tsx", import.meta.url), "utf8");

function eventCallback() {
  const start = panel.indexOf("(event) => {");
  assert.ok(start >= 0, "AgentPanel.tsx 应保留 postChat 的 (event) => 回调");
  const end = panel.indexOf("controller.signal", start);
  assert.ok(end > start, "AgentPanel.tsx 应把中止信号传给 postChat");
  return panel.slice(start, end);
}

test("AC-1 任意事件的会话编号立即保存到内存与本地存储", () => {
  const callback = eventCallback();
  const firstBranch = callback.search(/event\.event\s*===\s*["']/);
  assert.ok(firstBranch >= 0, "回调应按事件类型分发");
  const idPos = callback.search(/conversation_id/);
  assert.ok(idPos >= 0, "事件回调应读取 conversation_id");
  assert.ok(idPos < firstBranch, "conversation_id 必须在事件分发之前统一处理，不能只在 done 分支里保存");
  const storePos = callback.search(/localStorage\.setItem\(\s*STORAGE_KEY/);
  assert.ok(storePos >= 0, "收到会话编号应写入 localStorage");
  assert.ok(storePos < firstBranch, "会话编号在事件分发前保存，刷新后才能取回该会话");
  assert.ok(callback.search(/conversationRef\.current\s*=/) >= 0, "收到会话编号应更新内存引用");
});

test("AC-1 停止后在事件分发前忽略后续事件并显示已停止", () => {
  const callback = eventCallback();
  const firstBranch = callback.search(/event\.event\s*===\s*["']/);
  assert.ok(firstBranch >= 0, "回调应按事件类型分发");
  const guard = /if\s*\([^)]*(?:abort|stop|active|cancel|ignore)[^)]*\)\s*(?:\{\s*)?return\b/i.exec(
    callback.slice(0, firstBranch)
  );
  assert.ok(guard, "停止后回调须在分发事件前忽略该流后续到达的事件");
  assert.match(panel, /aborted\s*\?\s*"已停止"/, "中止后该轮应显示「已停止」");
  assert.match(panel, /aria-label="停止"/, "回答进行中保留停止按钮");
});

test("AC-3 未配置密钥时输入与发送可用且保留未配置提示", () => {
  assert.equal(
    /disabled=\{[^}]*!configured/.test(panel),
    false,
    "未配置密钥时不应禁用输入框与发送按钮，只有 /api/chat/info 未取回时才禁用"
  );
  assert.equal(
    /placeholder=\{[^}]*configured/.test(panel),
    false,
    "未配置密钥时输入提示沿用普通文案"
  );
  assert.match(panel, /info\s*&&\s*!configured[\s\S]*未配置/, "保留「未配置」徽标与顶部说明横幅");
  assert.match(panel, /对话通道未配置/, "保留未配置说明横幅");
  assert.match(panel, /disabled=\{[^}]*info\s*===?\s*null|disabled=\{[^}]*!info/, "仅在 /api/chat/info 尚未取回时禁用输入");
});
