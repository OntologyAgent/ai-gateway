import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const read = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `找不到片段起点：${startMarker}`);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, `找不到片段终点：${endMarker}`);
  return source.slice(start, end);
}

test("AC-1 条形图读取 truncated 标记显示已截断，表格保持同样提示", () => {
  const surface = read("components/app/a2ui/A2uiSurface.tsx");
  const table = between(surface, "function A2uiTable(", "function A2uiBarChart(");
  assert.match(table, /item\.truncated/, "A2uiTable 必须读取服务端下发的 item.truncated 标记");
  assert.match(table, /已截断/, "A2uiTable 必须显示「已截断」文字提示");
  assert.match(
    table,
    /text-\[length:var\(--text-caption\)\][^"`]*text-faint|text-faint[^"`]*text-\[length:var\(--text-caption\)\]/,
    "A2uiTable 截断提示沿用 text-caption / text-faint 样式",
  );

  const chart = between(surface, "function A2uiBarChart(", "function A2uiForm(");
  assert.match(chart, /item\.truncated/, "A2uiBarChart 必须读取服务端下发的 item.truncated 标记");
  assert.match(chart, /已截断/, "A2uiBarChart 必须显示「已截断」文字提示");
  assert.match(
    chart,
    /text-\[length:var\(--text-caption\)\][^"`]*text-faint|text-faint[^"`]*text-\[length:var\(--text-caption\)\]/,
    "条形图截断提示沿用表格的 text-caption / text-faint 样式",
  );
  assert.doesNotMatch(
    chart,
    /MAX_SERIES|series\.length\s*(?:>|>=|<|<=)\s*\d+|series\.length\s*===\s*12/,
    "前端不得复制上限常量或按数组长度推断截断",
  );
});

test("AC-2 ChatUI 保存并折叠展示本轮诊断", () => {
  const panel = read("components/app/AgentPanel.tsx");
  const turnType = between(panel, "type Turn = {", "type Pending");
  assert.match(turnType, /diagnostics\s*:\s*string\[\]/, "Turn 必须增加 diagnostics: string[]");

  const doneAt = panel.indexOf('event.event === "done"');
  assert.ok(doneAt >= 0, "AgentPanel 缺少 done 事件处理");
  const doneBlock = panel.slice(doneAt, doneAt + 700);
  assert.match(doneBlock, /event\.data\.diagnostics/, "done 事件必须保存 event.data.diagnostics");

  const initCount = (panel.match(/diagnostics\s*:\s*\[\]/g) || []).length;
  const helperInit = /function\s+\w*[Tt]urn\w*\s*\(|const\s+\w*[Tt]urn\w*\s*=/.test(panel);
  assert.ok(
    initCount >= 2 || (initCount >= 1 && helperInit),
    "新增轮次与历史恢复轮次都必须初始化 diagnostics 为空数组",
  );

  assert.match(panel, /<details/, "本轮诊断需使用原生 details 折叠展示");
  assert.match(panel, /本轮诊断/, "折叠标题必须包含「本轮诊断」");
  assert.match(panel, /turn\.diagnostics\.length/, "非空时才展示本轮诊断");
  assert.match(panel, /turn\.diagnostics\.map/, "诊断需逐条列表展示");
});

test("AC-2 对话日志页既有诊断展示与已截断标记保持不变", () => {
  const page = read("pages/ChatLogs.tsx");
  const lib = read("lib/chatLogs.ts");
  assert.match(page, /label="诊断"/, "对话日志页必须保留诊断区块");
  assert.ok(page.includes('item.includes("已截断")'), "对话日志页必须保留已截断标记识别");
  assert.ok(page.includes("已截断"), "对话日志页必须展示已截断标记");
  assert.ok(
    page.includes("/api/chat/logs") || lib.includes("/api/chat/logs"),
    "对话日志页仍通过既有接口读取对话日志",
  );
});
