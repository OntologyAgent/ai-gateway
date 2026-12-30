import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

// 议题 #208：首页概览近 24 小时用量与待处理熔断口径。
// 设计：docs/design/208-首页概览近24小时用量与待处理熔断.md。
// 动态装载 usage.ts：实现缺失时本文件用例按条失败，不拖垮前端其余测试。
let usageModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/usage.ts", import.meta.url), "utf8").replaceAll(
    "import.meta.env",
    "({})",
  );
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  usageModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  usageModule = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const repoRoot = fileURLToPath(new URL("../../..", import.meta.url));

function exported(name) {
  const value = usageModule[name];
  assert.equal(typeof value, "function", `src/lib/usage.ts 尚未导出函数 ${name}`);
  return value;
}

function readSource(relativePath) {
  return readFileSync(join(sourceRoot, relativePath), "utf8");
}

function readRepoFile(relativePath) {
  return readFileSync(join(repoRoot, relativePath), "utf8");
}

function round4(value) {
  return Math.round(value * 10000) / 10000;
}

function propExpression(source, prop) {
  const start = source.indexOf(`${prop}={`);
  if (start < 0) return null;
  let i = start + prop.length + 2;
  let depth = 1;
  let quote = null;
  for (; i < source.length; i += 1) {
    const ch = source[i];
    if (quote) {
      if (ch === "\\") {
        i += 1;
        continue;
      }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === "`") {
      quote = ch;
      continue;
    }
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start + prop.length + 2, i);
    }
  }
  return null;
}

test("AC-1 usage.ts 新增近 24 小时窗口汇总请求函数，默认 hours=24 并透传小时", async () => {
  const fetchWindowSummary = exported("fetchOverviewWindowSummary");
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return {
      status: 200,
      ok: true,
      json: async () => ({
        sampled_at: "2026-12-30T00:00:00Z",
        hours: 24,
        total: 1,
        failed: 0,
        rejected: 0,
        by_status: { "200": 1 },
      }),
    };
  };
  try {
    const body = await fetchWindowSummary();
    assert.equal(calls.length, 1);
    const defaultUrl = new URL(calls[0].url, "http://test");
    assert.equal(defaultUrl.pathname, "/api/usage/summary/window");
    assert.equal(defaultUrl.searchParams.get("hours"), "24");
    assert.deepEqual(body.by_status, { "200": 1 });
    assert.equal(body.total, 1);

    await fetchWindowSummary(6);
    assert.equal(calls.length, 2);
    const customUrl = new URL(calls[1].url, "http://test");
    assert.equal(customUrl.pathname, "/api/usage/summary/window");
    assert.equal(customUrl.searchParams.get("hours"), "6");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-1 窗口汇总可用率与错误率按 total/failed/rejected 计算，无调用为 null", () => {
  const usageWindowRates = exported("usageWindowRates");
  assert.deepEqual(usageWindowRates({ total: 7, failed: 1, rejected: 2 }), {
    availabilityRate: round4(6 / 7),
    errorRate: round4(3 / 7),
  });
  assert.deepEqual(usageWindowRates({ total: 10, failed: 1, rejected: 1 }), {
    availabilityRate: 0.9,
    errorRate: 0.2,
  });
  assert.deepEqual(usageWindowRates({ total: 2, failed: 2, rejected: 0 }), {
    availabilityRate: 0,
    errorRate: 1,
  });
  assert.deepEqual(usageWindowRates({ total: 0, failed: 0, rejected: 0 }), {
    availabilityRate: null,
    errorRate: null,
  });
});

test("AC-1 概览用量块改读近 24 小时窗口数据源，文案与状态码分布口径同步", () => {
  const overview = readSource("pages/Overview.tsx");
  assert.doesNotMatch(overview, /fetchUsageSummary/, "概览不应再调今日自然日的日汇总 fetchUsageSummary");
  assert.doesNotMatch(overview, /fetchUsageWindowSummary/, "概览不应调用健康页的 fetchUsageWindowSummary（#206，/api/usage/events/summary）");
  assert.match(
    overview,
    /fetchOverviewWindowSummary\(\s*(?:24)?\s*\)/,
    "概览应调用 fetchOverviewWindowSummary（默认或显式 hours=24；#206 已占用 fetchUsageWindowSummary）",
  );
  assert.match(overview, /usageWindowRates\(/, "概览应使用 usageWindowRates 按 total/failed/rejected 计算比率");
  assert.match(overview, /usage\.total/, "请求总数应取新响应 total");
  assert.match(overview, /usage\.failed/, "5xx 失败数应取新响应 failed");
  assert.match(overview, /usage\.rejected/, "被拒数应取新响应 rejected");
  assert.match(overview, /usage\.by_status/, "状态码分布应取新响应 by_status");

  assert.ok(overview.includes("近 24 小时请求"), "指标卡标题应为「近 24 小时请求」");
  assert.ok(overview.includes("近 24 小时状态码分布"), "状态码分布标题应为「近 24 小时状态码分布」");
  assert.ok(overview.includes("近 24 小时没有用量事件。"), "空态应为「近 24 小时没有用量事件。」");
  assert.doesNotMatch(overview, /今日/, "概览不应再出现「今日」口径文案");
  assert.doesNotMatch(overview, /tzLabel/, "滚动窗口不依赖统计时区，用量块应去掉时区标签");
  assert.doesNotMatch(
    overview,
    /availability_rate|error_rate|timezone_label/,
    "窗口汇总响应不含 availability_rate/error_rate/timezone_label，概览不应再直接读取",
  );

  // 其它区块与分块降级保持
  assert.ok(overview.includes("快捷入口"));
  assert.ok(overview.includes("最近变更"));
  assert.ok(overview.includes("其它块不受影响"));
  assert.match(overview, /settle\(/);
  assert.match(overview, /fetchGatewayCircuits\(/);
});

test("AC-1 浏览器回归脚本概览断言同步近 24 小时文案", () => {
  const script = readRepoFile("aigateway-admin/scripts/check-overview.mjs");
  assert.ok(script.includes("近 24 小时请求"), "回归脚本应断言「近 24 小时请求」指标卡");
  assert.ok(script.includes("近 24 小时状态码分布"), "回归脚本应断言「近 24 小时状态码分布」区块");
  assert.doesNotMatch(script, /今日（/, "回归脚本不应再断言「今日（…）」旧标题");
  assert.ok(script.includes("**/api/usage/summary/window*"), "分块降级拦截应覆盖新窗口接口");
});

test("AC-2 待处理熔断主数值只计打开中线路，半开探测在提示中标明不计入", () => {
  const overview = readSource("pages/Overview.tsx");
  assert.match(overview, /item\.state === "open"/, "打开中仍按快照 state === open 统计");
  assert.match(overview, /item\.state === "half_open"/, "半开探测仍按快照 state === half_open 统计");

  const start = overview.indexOf('label="待处理熔断"');
  assert.ok(start >= 0, "Overview.tsx 缺少「待处理熔断」指标卡");
  const end = overview.indexOf("/>", start);
  assert.ok(end > start, "待处理熔断指标卡未闭合");
  const card = overview.slice(start, end);

  const valueExpr = (propExpression(card, "value") ?? "").replace(/\s+/g, " ").trim();
  assert.match(
    valueExpr,
    /openCount === null \? "—" : String\(openCount\)/,
    "主数值应只取打开中数量，为 null 显示「—」，为 0 显示 0：实际为 " + valueExpr,
  );
  assert.doesNotMatch(valueExpr, /halfCount/, "主数值不应把半开探测计入");

  const hintExpr = propExpression(card, "hint") ?? "";
  assert.match(hintExpr, /打开中/, "提示应保留打开中数量");
  assert.match(hintExpr, /半开探测/, "提示应保留半开探测数量");
  assert.match(hintExpr, /不计入/, "提示应标明半开探测不计入主数值");
  assert.match(hintExpr, /halfCount/, "提示应展示半开探测数量");

  const toneExpr = propExpression(card, "tone") ?? "";
  assert.match(toneExpr, /openCount/, "警示色只随打开中数量变化");
  assert.match(toneExpr, /circuitsIssue/, "快照读取失败仍显示警示色");
  assert.doesNotMatch(toneExpr, /halfCount/, "警示色不应随半开数量变化");
});

test("既有健康页打开中计数与日汇总函数保留（健康页失败统计按 #206 改用滚动汇总）", () => {
  const health = readSource("pages/Health.tsx");
  assert.match(
    health,
    /const openCount = items\.filter\(\(item\) => item\.state === "open"\)\.length;/,
    "健康页「熔断（打开中）」仍按 state === open 计数",
  );
  assert.match(
    health,
    /fetchUsageWindowSummary\(\s*\{\s*hours:\s*24\s*,?\s*\}\s*\)/,
    "健康页失败统计按 #206 使用滚动窗口汇总 fetchUsageWindowSummary({ hours: 24 })",
  );
  assert.doesNotMatch(health, /fetchUsageSummary\(/, "健康页不再读今日自然日日汇总（#206 口径统一为近 24 小时）");
  assert.ok(health.includes("半开探测"));

  const usageSource = readSource("lib/usage.ts");
  assert.match(usageSource, /export async function fetchUsageSummary\(/, "既有 fetchUsageSummary 保留");
  assert.match(usageSource, /\/api\/usage\/summary\?window_days=/, "既有日汇总请求路径不变");
  assert.match(usageSource, /export async function fetchUsageEvents\(/, "既有明细查询函数保留");
});
