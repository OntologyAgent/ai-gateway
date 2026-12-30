import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

// 议题 #206：熔断与失败页近 24 小时失败汇总口径统一。
// 设计：docs/design/206-熔断与失败页近24小时失败汇总.md。
// 动态装载 usage.ts：实现未完成时让本文件内的用例按条失败，不拖垮其余前端测试。
let usageModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/usage.ts", import.meta.url), "utf8").replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  usageModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  usageModule = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));
const healthSource = readFileSync(join(sourceRoot, "pages/Health.tsx"), "utf8");
const usageSource = readFileSync(join(sourceRoot, "lib/usage.ts"), "utf8");
const featureMapSource = readFileSync(join(repoRoot, "docs/feature-map.md"), "utf8");
const checkHealthSource = readFileSync(join(repoRoot, "aigateway-admin/scripts/check-health.mjs"), "utf8");

test("AC-1 fetchUsageWindowSummary 调 /api/usage/events/summary 并带上 hours", async () => {
  const fetchUsageWindowSummary = usageModule.fetchUsageWindowSummary;
  assert.equal(typeof fetchUsageWindowSummary, "function", "src/lib/usage.ts 尚未导出 fetchUsageWindowSummary");
  const originalFetch = globalThis.fetch;
  const calls = [];
  const payload = {
    sampled_at: "2026-12-30T00:00:00Z",
    hours: 24,
    total: 5,
    failed: 2,
    rejected: 2,
    by_status: { "200": 1, "500": 2, "401": 1, "429": 1 },
  };
  try {
    globalThis.fetch = async (url, init) => {
      calls.push({ url: String(url), init });
      return new Response(JSON.stringify(payload), { status: 200, headers: { "content-type": "application/json" } });
    };
    const result = await fetchUsageWindowSummary({ hours: 24 });
    assert.deepEqual(result, payload);
    const first = new URL(calls[0].url, "http://test.invalid");
    assert.equal(first.pathname, "/api/usage/events/summary");
    assert.equal(first.searchParams.get("hours"), "24");

    await fetchUsageWindowSummary({ hours: 6 });
    const second = new URL(calls[1].url, "http://test.invalid");
    assert.equal(second.pathname, "/api/usage/events/summary");
    assert.equal(second.searchParams.get("hours"), "6");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-1/AC-2 熔断与失败页顶部与失败汇总共用近 24 小时滚动汇总响应", () => {
  assert.match(
    healthSource,
    /import\s+\{[^}]*fetchUsageWindowSummary[^}]*\}\s+from\s+["']@\/lib\/usage["']/,
    "Health.tsx 应从 @/lib/usage 引入 fetchUsageWindowSummary",
  );
  assert.match(
    healthSource,
    /fetchUsageWindowSummary\s*\(\s*\{\s*hours:\s*24\s*,?\s*\}\s*\)/,
    "Health.tsx 应调用 fetchUsageWindowSummary({ hours: 24 })",
  );
  assert.doesNotMatch(healthSource, /fetchUsageSummary\b/, "Health.tsx 不再调用日汇总 fetchUsageSummary");
  assert.doesNotMatch(healthSource, /今日\s*5xx/, "页面失败统计不再出现今日口径");
  assert.doesNotMatch(healthSource, /tzLabel|timezone_label/, "滚动窗口不依赖统计时区，顶部不再显示时区标签");

  const topAt = healthSource.indexOf("近 24 小时 5xx");
  assert.ok(topAt >= 0, "顶部卡片须显示「近 24 小时 5xx」");
  const topBlock = healthSource.slice(topAt, topAt + 500);
  const topVarMatch = /(\w+)\s*\?\s*\1\.failed\s*:\s*["']—["']/.exec(topBlock) ?? /(\w+)\s*\??\.failed\b/.exec(topBlock);
  assert.ok(topVarMatch, "顶部「近 24 小时 5xx」须取滚动汇总的 failed");
  const summaryVar = topVarMatch[1];
  const field = summaryVar.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  assert.match(healthSource, new RegExp(`${field}\\s*\\??\\.failed\\b`), "顶部与区域都应使用同一汇总对象");
  assert.match(healthSource, new RegExp(`Object\\.entries\\(\\s*${field}\\s*\\??\\.by_status`), "状态码分布须取汇总响应的 by_status");

  const regionAt = healthSource.indexOf("近 24 小时失败请求（5xx）");
  assert.ok(regionAt >= 0, "区域标题保持「近 24 小时失败请求（5xx）」");
  const regionBlock = healthSource.slice(regionAt, regionAt + 800);
  assert.match(regionBlock, new RegExp(`${field}\\s*\\??\\.total`), "区域请求总数须取滚动汇总的 total");
  assert.match(regionBlock, new RegExp(`${field}\\s*\\??\\.failed`), "区域 5xx 失败数须取滚动汇总的 failed");
  assert.match(regionBlock, new RegExp(`${field}\\s*\\??\\.rejected`), "区域被拒数须取滚动汇总的 rejected");
  assert.ok(regionBlock.includes("次请求"), "区域文案应展示请求总数");
  assert.ok(regionBlock.includes("401/429"), "区域文案应展示 401/429 被拒");
  assert.equal(
    (healthSource.match(new RegExp(`${field}\\s*\\??\\.failed\\b`, "g")) ?? []).length >= 2,
    true,
    "顶部 5xx 与区域失败数必须来自同一 failed 值",
  );

  const setter = "set" + summaryVar[0].toUpperCase() + summaryVar.slice(1);
  assert.match(
    healthSource,
    new RegExp(`${setter}\\(\\s*\\w+\\.value\\s*\\)`),
    `汇总状态 ${summaryVar} 应由 fetchUsageWindowSummary 的结果写入`,
  );
  assert.doesNotMatch(healthSource, /method:\s*["'](?:POST|PUT|PATCH|DELETE)["']/, "页面只读，不发送写请求");
});

test("AC-2 功能地图 FM-46 与健康检查脚本同步为近 24 小时 5xx", () => {
  const start = featureMapSource.indexOf("### FM-46");
  assert.ok(start >= 0, "docs/feature-map.md 缺少 FM-46");
  const next = featureMapSource.indexOf("\n### ", start + 1);
  const section = featureMapSource.slice(start, next > start ? next : featureMapSource.length);
  assert.ok(section.includes("近 24 小时 5xx"), "FM-46 期望文案须改为「近 24 小时 5xx」");
  assert.ok(!section.includes("今日 5xx"), "FM-46 不再保留「今日 5xx」旧口径");
  assert.ok(section.includes("/health"), "FM-46 仍指向 /health");

  assert.ok(checkHealthSource.includes("近 24 小时 5xx"), "check-health.mjs 页面检查须核对「近 24 小时 5xx」");
  assert.ok(!checkHealthSource.includes("今日 5xx"), "check-health.mjs 不留「今日 5xx」旧文案");
});

test("历史守卫：熔断状态、线路表与近 24 小时失败列表调用保持不变", () => {
  assert.ok(healthSource.includes("fetchGatewayCircuits()"), "熔断快照仍取网关只读接口");
  const failCallAt = healthSource.indexOf("fetchUsageEvents(");
  assert.ok(failCallAt >= 0, "失败请求列表仍调用 fetchUsageEvents");
  const failCall = healthSource.slice(failCallAt, failCallAt + 160);
  assert.match(failCall, /hours:\s*24/, "失败列表仍查近 24 小时");
  assert.match(failCall, /status:\s*["']5xx["']/, "失败列表仍只查 5xx");
  assert.match(failCall, /limit:\s*20/, "失败列表分页条数不变");

  for (const marker of [
    "熔断与失败",
    "熔断（打开中）",
    "半开探测",
    "正常",
    "线路",
    "状态",
    "连续失败",
    "打开 / 剩余冷却",
    "最近失败",
    "近 24 小时失败请求（5xx）",
  ]) {
    assert.ok(healthSource.includes(marker), `熔断与失败页应保留「${marker}」`);
  }
  assert.doesNotMatch(healthSource, /method:\s*["'](?:POST|PUT|PATCH|DELETE)["']/, "页面只读，没有写操作");

  assert.match(
    usageSource,
    /export async function fetchUsageEvents[\s\S]*?return \(await get\("\/api\/usage\/events\?"/,
    "fetchUsageEvents 仍请求 /api/usage/events",
  );
  assert.match(usageSource, /params\.set\("status", filter\.status\)/, "fetchUsageEvents 仍按 status 过滤");
});
