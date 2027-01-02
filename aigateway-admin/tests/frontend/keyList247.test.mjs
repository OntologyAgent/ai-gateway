import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #247：在列表里看清每把密钥（页面列表/详情缺省文案、A2UI 备注列展示截断与悬浮全文）。
// 测试方案：docs/test/247-在列表里看清每把密钥.md；设计：docs/design/247-在列表里看清每把密钥.md。
// 契约：
// - 页面列表维持列与行内顺序：近 N 天无调用「近 N 天未使用」（N=usage.window_days）、本月无调用「本月无调用」、
//   用量不可读「算不出来」、无到期「永不过期」、缺到期列不显示该行、无前缀显示 id；别名/备注缺省紧凑不占位；
//   #251 批量栏与既有列不回归；
// - 页面详情：本月调用/令牌无调用显示「本月无调用」而非 0；近 N 天无调用「近 N 天未使用」、提示写明
//   「近 N 天最近一次调用时间（含失败/被拒）」；无别名/无备注「未设置别名」「未设置备注」；无到期「永不过期」、
//   缺到期列「库缺到期列」；无创建时间「—」、缺创建列「库缺创建时间列」；不可读显示「—」并给原因；
// - A2UI 表格「备注」列单行省略（truncate）+ 最大宽度 + title 悬浮全文，其余列渲染不变；
// - 状态文案/色调（#250/#270）与用量不可读原因映射保持；
// - 页面无密钥明文/哈希展示、无导出入口。
const keys = await import("../../src/lib/keys.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `找不到片段起点：${startMarker}`);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, `找不到片段终点：${endMarker}`);
  return source.slice(start, end);
}

test("AC-1 密钥列表页缺省文案与既有列/批量栏：近 N 天未使用、本月无调用、算不出来、永不过期、无前缀显示 id", () => {
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /近 \{usage\.window_days\} 天未使用/, "近 N 天无调用显示「近 N 天未使用」，N 取 usage.window_days");
  assert.match(keysPage, /本月无调用/, "本月无调用显示「本月无调用」");
  const unreadable = keysPage.match(/算不出来/g) || [];
  assert.ok(unreadable.length >= 3, "用量不可读时横幅与逐行（最后/本月）显示「算不出来」");
  assert.match(keysPage, /usageWhy/, "用量不可读时保留顶部原因横幅");
  assert.match(
    keysPage,
    /k\.expires_at === null \? "永不过期" : fmtTimeShort\(k\.expires_at\)/,
    "无到期显示「永不过期」",
  );
  assert.match(keysPage, /k\.expires_at !== undefined \?/, "缺到期列不显示到期行");
  assert.match(keysPage, /k\.key_prefix \?[\s\S]{0,320}?k\.id/, "无前缀显示 id");
  assert.match(keysPage, /k\.key_alias/, "有别名时展示别名");
  assert.match(keysPage, /k\.note/, "有备注时展示备注");
  assert.equal(keysPage.includes("未设置别名"), false, "列表别名/备注缺省保持紧凑不占位（别名）");
  assert.equal(keysPage.includes("未设置备注"), false, "列表别名/备注缺省保持紧凑不占位（备注）");

  // #251 批量栏与既有列不回归
  for (const label of ["Key", "归属", "状态", "近况", "配额", "操作"]) {
    assert.ok(keysPage.includes(label), `既有列「${label}」保留`);
  }
  assert.match(keysPage, /BatchActionBar/, "批量操作栏保留");
  assert.ok(keysPage.includes('aria-label="全选密钥"'), "全选勾选框保留");
  assert.ok(keysPage.includes('aria-label={"选择密钥 "'), "行选择勾选框保留");
});

test("AC-1 密钥详情页缺省文案：本月无调用、近 N 天未使用与含失败/被拒提示、未设置别名/备注、库缺创建时间列", () => {
  const detail = readSource("pages/KeyDetail.tsx");

  const monthCallsCard = /<MetricCard label="本月调用"[\s\S]{0,500}?\/>/.exec(detail);
  assert.ok(monthCallsCard, "详情页保留本月调用卡片");
  assert.ok(monthCallsCard[0].includes("本月无调用"), "本月调用无调用时显示「本月无调用」而非 0");
  assert.equal(monthCallsCard[0].includes("String(key.month_calls ?? 0)"), false, "本月调用不得把空值显示为 0");
  assert.match(monthCallsCard[0], /:\s*"—"/, "用量不可读时显示「—」");

  const monthTokensCard = /<MetricCard label="本月令牌"[\s\S]{0,500}?\/>/.exec(detail);
  assert.ok(monthTokensCard, "详情页保留本月令牌卡片");
  assert.ok(monthTokensCard[0].includes("本月无调用"), "本月令牌无调用时显示「本月无调用」而非 0");
  assert.match(monthTokensCard[0], /:\s*"—"/, "用量不可读时显示「—」");

  const lastUsedCard = /<MetricCard label="最后使用"[\s\S]{0,600}?\/>/.exec(detail);
  assert.ok(lastUsedCard, "详情页保留最后使用卡片");
  assert.ok(lastUsedCard[0].includes("天未使用"), "近 N 天无调用显示「近 N 天未使用」");
  assert.ok(lastUsedCard[0].includes("window_days"), "近 N 天的 N 取 usage.window_days");
  assert.ok(
    lastUsedCard[0].includes("最近一次调用时间（含失败/被拒）"),
    "提示写明「近 N 天最近一次调用时间（含失败/被拒）」",
  );
  assert.match(lastUsedCard[0], /usageWhy/, "用量不可读时给原因");
  assert.match(lastUsedCard[0], /:\s*"—"/, "用量不可读时显示「—」");

  assert.match(detail, /未设置别名/, "无别名显示「未设置别名」");
  assert.match(detail, /未设置备注/, "无备注显示「未设置备注」");
  assert.equal(detail.includes('key.key_alias || "—"'), false, "别名缺省不再显示「—」");
  assert.equal(detail.includes('key.note || "—"'), false, "备注缺省不再显示「—」");

  assert.match(detail, /库缺创建时间列/, "缺创建时间列显示「库缺创建时间列」");
  assert.match(detail, /key\.created_at === undefined[\s\S]{0,60}?库缺创建时间列/, "创建时间区分缺列与空值");
  assert.match(detail, /key\.created_at \? fmtTimeShort\(key\.created_at\) : "—"/, "无创建时间显示「—」");

  assert.ok(detail.includes("库缺到期列"), "缺到期列显示「库缺到期列」");
  assert.ok(detail.includes("永不过期"), "无到期显示「永不过期」");
});

test("AC-1 A2UI 表格备注列单行截断并以 title 悬浮全文，其余列渲染不变", () => {
  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  const table = between(surface, "function A2uiTable(", "function A2uiBarChart(");
  assert.ok(table.includes("备注"), "A2uiTable 按「备注」列名识别备注列");
  assert.match(table, /truncate/, "备注列单元格单行省略");
  assert.match(table, /max-w-/, "备注列单元格限制最大宽度");
  assert.match(table, /\btitle=\{/, "备注列单元格通过 title 悬浮显示全文");
  assert.match(table, /\{cell\}/, "单元格仍渲染服务端下发的原值");
  assert.match(table, /columns\.map\(/, "列集合仍按服务端下发的 columns 动态渲染");
  assert.match(table, /item\.truncated/, "保留服务端截断标记");
  assert.ok(table.includes("已截断"), "保留「已截断」提示");
});

test("AC-1/AC-2 状态文案/色调与用量不可读原因映射保持（#250/#270 共享口径）", () => {
  assert.equal(keys.keyStatusLabel.active, "启用中");
  assert.equal(keys.keyStatusLabel.blocked, "已封禁");
  assert.equal(keys.keyStatusLabel.revoked, "已吊销");
  assert.equal(keys.keyStatusLabel.expired, "已过期");
  assert.equal(keys.keyStatusText("blocked"), "已封禁");
  assert.equal(keys.keyStatusTone.active, "ok");
  assert.equal(keys.keyStatusTone.blocked, "danger");
  assert.equal(keys.keyStatusTone.revoked, "off");
  assert.equal(keys.keyStatusTone.expired, "off");
  const why = keys.usageUnavailableWhy;
  assert.ok(why.usage_db_not_configured.includes("没有接用量库"), why.usage_db_not_configured);
  assert.ok(why.usage_db_unreadable.includes("读不了"), why.usage_db_unreadable);
  assert.ok(why.usage_summary_not_ready.includes("用量汇总表"), why.usage_summary_not_ready);
  assert.ok(why.usage_summary_rebuild_required.includes("统计时区"), why.usage_summary_rebuild_required);
  assert.ok(why.too_many_keys_for_usage_lookup.includes("密钥太多"), why.too_many_keys_for_usage_lookup);
  assert.equal(keys.fmtTimeShort(""), "—");
  assert.equal(keys.fmtTimeShort(null), "—");
  assert.equal(keys.fmtTimeShort("not-a-time"), "not-a-time", "读不出来的时间原样显示");
  assert.equal(keys.keyTypeOf({ user_id: "u1" }), "personal");
  assert.equal(keys.keyTypeOf({ user_id: "u1", team_id: "tm1" }), "team_member");
  assert.equal(keys.keyTypeOf({ team_id: "tm1" }), "team");
  assert.equal(keys.keyTypeOf({ is_service_account: true, team_id: "tm1" }), "service_account");
  assert.equal(keys.keyTypeOf({ agent_id: "ag1" }), "agent");
});

test("AC-1 页面只读接口路径不变、无导出与密钥材料展示", () => {
  const lib = readSource("lib/keys.ts");
  assert.ok(lib.includes("/api/keys${keysQueryString(filter)}"), "列表只走 GET /api/keys");
  assert.ok(lib.includes("/api/keys/${encodeURIComponent(id)}"), "详情只走 GET /api/keys/{id}");
  for (const [name, source] of [
    ["pages/Keys.tsx", readSource("pages/Keys.tsx")],
    ["pages/KeyDetail.tsx", readSource("pages/KeyDetail.tsx")],
  ]) {
    assert.equal(/key_hash/.test(source), false, `${name} 不展示密钥哈希`);
    assert.equal(/导出|下载|\bcsv\b|download/i.test(source), false, `${name} 不提供导出/下载入口`);
  }
  const detail = readSource("pages/KeyDetail.tsx");
  assert.ok(detail.includes("allowedModelsDetailText(key.allowed_models)"), "详情可用模型展示维持现有契约");
});
