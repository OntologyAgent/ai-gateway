import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #242：告警页补阈值/条件、订阅角色与事件详情列；用量事件页补请求编号与日期范围筛选。
const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");

function readSource(...parts) {
  const full = join(sourceRoot, ...parts);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${parts.join("/")}`);
  return readFileSync(full, "utf8");
}

test("告警页展示规则阈值/条件、订阅角色与事件详情列", () => {
  const alerts = readSource("pages", "Alerts.tsx");
  assert.match(alerts, /阈值\/条件/, "规则表需要「阈值/条件」列");
  assert.match(alerts, /订阅角色/, "规则表需要「订阅角色」列");
  assert.match(alerts, /"详情"/, "事件表需要「详情」列");
  assert.match(alerts, /config_summary/, "规则表需要展示 /api/alerts 的 config_summary");
  assert.match(alerts, /subscriber_roles/, "规则表需要展示 subscriber_roles");
  assert.match(alerts, /detail_summary/, "事件表需要展示 /api/alerts 的 detail_summary");
});

test("用量事件页新增请求编号与日期范围筛选并接到接口参数", () => {
  const page = readSource("pages", "UsageEvents.tsx");
  const lib = readSource("lib", "usage.ts");
  assert.match(page, /请求编号/, "筛选区需要「请求编号」输入");
  assert.match(page, /日期范围/, "筛选区需要「日期范围」起止时间");
  assert.match(lib, /requestId\??:\s*string/, "UsageEventFilter 需要 requestId");
  assert.match(lib, /from\??:\s*string/, "UsageEventFilter 需要 from");
  assert.match(lib, /to\??:\s*string/, "UsageEventFilter 需要 to");
  const fnStart = lib.indexOf("export async function fetchUsageEvents");
  assert.ok(fnStart >= 0, "缺少 fetchUsageEvents");
  const fn = lib.slice(fnStart);
  assert.match(fn, /params\.set\("request_id"/, "fetchUsageEvents 需要传 request_id");
  assert.match(fn, /params\.set\("from"/, "fetchUsageEvents 需要传 from");
  assert.match(fn, /params\.set\("to"/, "fetchUsageEvents 需要传 to");
  const callMatch = page.match(/fetchUsageEvents\(\{([\s\S]*?)\n\s*\}\)/);
  assert.ok(callMatch, "页面需要调用 fetchUsageEvents");
  assert.match(callMatch[1], /requestId/, "页面调用需要传 requestId");
  assert.match(callMatch[1], /\bfrom\b/, "页面调用需要传 from");
  assert.match(callMatch[1], /\bto\b/, "页面调用需要传 to");
});
