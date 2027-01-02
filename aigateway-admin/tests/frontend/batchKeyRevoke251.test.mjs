import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #251：批量吊销密钥并受权限与二次验证约束（前端判定、计数、提示与确认卡逐项提示）。
// 设计：docs/design/251-批量吊销密钥.md；测试方案：docs/test/251-批量吊销密钥.md。
const batch = await import("../../src/lib/batch.ts");
const permissionsModule = await import("../../src/lib/permissions.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function exportFn(name) {
  const value = batch[name];
  assert.equal(typeof value, "function", `src/lib/batch.ts 尚未导出纯函数 ${name}`);
  return value;
}

function keyStatusUniverse() {
  // 从服务端状态全集动态读取，不硬编码易漂移的全局计数或完整清单。
  const source = readFileSync(join(sourceRoot, "..", "server", "core", "key_status.py"), "utf8");
  const match = /KEY_STATUSES\s*=\s*\(([\s\S]*?)\)/.exec(source);
  assert.ok(match, "server/core/key_status.py 应有 KEY_STATUSES 状态全集");
  const statuses = [...match[1].matchAll(/"([a-z_]+)"/g)].map((item) => item[1]);
  for (const known of ["active", "revoked", "blocked", "expired", "expiry_invalid"]) {
    assert.ok(statuses.includes(known), `KEY_STATUSES 应包含 ${known}`);
  }
  return statuses;
}

function expectedIgnoredCategory(status) {
  if (status === "revoked") return "revoked";
  if (status === "blocked") return "blocked";
  if (status === "expired" || status === "expiry_invalid") return "expired";
  return "unavailable";
}

function rowsFor(status, count, extra = {}) {
  return Array.from({ length: count }, (_, index) => ({
    id: `${status}-${index}`,
    status,
    enabled: status === "active",
    ...extra,
  }));
}

function summarize(rows, selected = new Set(rows.map((row) => row.id)), allowed) {
  return exportFn("summarizeBatchRevoke")(rows, selected, allowed);
}

function textsOf(summary) {
  return exportFn("batchRevokeTexts")(summary);
}

const T = (role, extra = {}) => ({
  role,
  actions: ["key.write", "team.write", "project.write", "identity.write", "quota.write", "org.invite", "team.invite", "chat.use"],
  scope: role === "platform_admin" ? null : "org",
  accountId: "acct-self-251",
  ...extra,
});

test("AC-1 批量可吊销只取展示状态 active，四类忽略计数与状态全集逐一对应（M=N+K）", () => {
  assert.equal(batch.MAX_BATCH_OPS, 50, "批量上限沿用全局限 50（来源：docs/design/251 第三节与 /api/change/plan ops 1–50）");
  const statuses = keyStatusUniverse();
  const rows = statuses.map((status, index) => ({
    id: `k-status-${index}`,
    status,
    enabled: index % 2 === 0,
  }));
  rows.push({ id: "k-active-enabled-false", status: "active", enabled: false });
  rows.push({ id: "k-revoked-enabled-true", status: "revoked", enabled: true });
  rows.push({ id: "k-missing-status", enabled: true });

  const selected = new Set(rows.map((row) => row.id));
  const summary = summarize(rows, selected);
  const expectedRevocable = rows.filter((row) => row.status === "active");

  assert.deepEqual(
    summary.revocable,
    expectedRevocable,
    "可吊销只取展示状态 active：enabled 为假但状态启用中仍纳入，enabled 为真但状态已吊销/已过期不纳入"
  );
  assert.deepEqual(
    exportFn("revocableRows")(rows, selected),
    expectedRevocable,
    "revocableRows 与 summarizeBatchRevoke 同一口径"
  );
  assert.equal(summary.selected, rows.length, "已选 M 为选中且存在于列表的行数");
  assert.equal(summary.ignored, rows.length - expectedRevocable.length, "已忽略 K = M - N");
  assert.equal(summary.selected, summary.revocable.length + summary.ignored, "M = N + K");

  const expectedCounts = { revoked: 0, blocked: 0, expired: 0, unavailable: 0 };
  for (const row of rows) {
    if (row.status === "active") continue;
    expectedCounts[expectedIgnoredCategory(row.status)] += 1;
  }
  assert.deepEqual(summary.ignoredByReason, expectedCounts, "四类忽略计数按状态全集逐一归类");
  const categoryTotal = Object.values(summary.ignoredByReason).reduce((sum, value) => sum + value, 0);
  assert.equal(categoryTotal, summary.ignored, "四类忽略数量之和等于已忽略 K");
  assert.equal(summary.ignoredByReason.revoked, 2, "已吊销状态 + enabled 为真但状态已吊销的行同归已吊销");
  assert.equal(summary.ignoredByReason.blocked, 1, "已封禁归已封禁");
  assert.equal(summary.ignoredByReason.expired, 2, "expired 与 expiry_invalid 同归已过期/到期时间无效");
  const expectedUnavailable =
    statuses.filter((status) => status !== "active" && expectedIgnoredCategory(status) === "unavailable").length + 1;
  assert.equal(summary.ignoredByReason.unavailable, expectedUnavailable, "其他非启用中状态与缺失状态归其他不可用");
});

test("AC-1 AC-2 批量可吊销按绑定范围过滤：范围内且启用中才可吊销，范围外与非启用中忽略", () => {
  const rows = [
    { id: "k-org-a-active", status: "active", organization_id: "org-a", team_id: null },
    { id: "k-org-a-revoked", status: "revoked", organization_id: "org-a", team_id: null },
    { id: "k-team-a-active", status: "active", organization_id: "org-a", team_id: "tm-a" },
    { id: "k-org-b-active", status: "active", organization_id: "org-b", team_id: "tm-b" },
    { id: "k-team-b-active", status: "active", organization_id: "org-b", team_id: "tm-b" },
  ];
  const selected = new Set(rows.map((row) => row.id));
  const allowedFor = (permissions) => (row) =>
    permissionsModule.canManageKey(permissions, row.organization_id, row.team_id);

  const orgAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  const orgSummary = summarize(rows, selected, allowedFor(orgAdmin));
  assert.deepEqual(
    orgSummary.revocable.map((row) => row.id),
    ["k-org-a-active", "k-team-a-active"],
    "组织管理员只批量吊销本组织启用中密钥"
  );
  assert.equal(orgSummary.selected, 5);
  assert.equal(orgSummary.ignored, 3);
  assert.equal(orgSummary.ignoredByReason.revoked, 1, "范围内已吊销归已吊销");
  assert.equal(orgSummary.ignoredByReason.unavailable, 2, "范围外启用中行不可吊销，归其他不可用");

  const teamAdmin = T("org_member", { managedTeamIds: ["tm-a"] });
  const teamSummary = summarize(rows, selected, allowedFor(teamAdmin));
  assert.deepEqual(
    teamSummary.revocable.map((row) => row.id),
    ["k-team-a-active"],
    "团队管理员只批量吊销管理团队启用中密钥"
  );

  const noWrite = T("ops", { actions: ["key.read"], adminOrgIds: [], managedTeamIds: [] });
  assert.equal(
    summarize(rows, selected, allowedFor(noWrite)).revocable.length,
    0,
    "无 key.write 时即使传行也没有可吊销项"
  );
  assert.equal(
    permissionsModule.canManageKey(noWrite, "org-a", "tm-a"),
    false,
    "无 key.write 无批量/单把管理范围"
  );
});

test("AC-2 D-1 组织管理员对本组织团队密钥（organization_id 为空、org_id 回退）可批量吊销，他组织/无组织/非启用中仍拒绝", () => {
  const orgAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  const fallbackOrgOf = (row) => row.organization_id || row.org_id;
  const allowed = (row) => permissionsModule.canManageKey(orgAdmin, fallbackOrgOf(row), row.team_id);

  const ownTeam = {
    id: "k-team-a",
    enabled: true,
    status: "active",
    organization_id: null,
    org_id: "org-a",
    team_id: "tm-a",
  };
  const otherTeam = {
    id: "k-team-b",
    enabled: true,
    status: "active",
    organization_id: null,
    org_id: "org-b",
    team_id: "tm-b",
  };
  const noOrgTeam = {
    id: "k-team-none",
    enabled: true,
    status: "active",
    organization_id: null,
    org_id: null,
    team_id: "tm-a",
  };
  const revokedOwnTeam = {
    id: "k-team-a-revoked",
    enabled: false,
    status: "revoked",
    organization_id: null,
    org_id: "org-a",
    team_id: "tm-a",
  };
  const rows = [ownTeam, otherTeam, noOrgTeam, revokedOwnTeam];

  assert.equal(
    permissionsModule.canManageKey(orgAdmin, ownTeam.organization_id, ownTeam.team_id),
    false,
    "不回退 org_id 时组织管理员无法管理本组织团队密钥（D-1 根因）"
  );
  assert.equal(
    permissionsModule.canManageKey(orgAdmin, fallbackOrgOf(ownTeam), ownTeam.team_id),
    true,
    "organization_id || org_id 回退后组织管理员可管理本组织团队密钥"
  );
  assert.equal(allowed(otherTeam), false, "他组织团队密钥仍不可管理");
  assert.equal(allowed(noOrgTeam), false, "无组织团队密钥仍不可管理");
  assert.equal(allowed(revokedOwnTeam), true, "已吊销本组织团队密钥范围判定为真，但批量按状态忽略");

  const selected = new Set(rows.map((row) => row.id));
  const summary = summarize(rows, selected, allowed);
  assert.equal(summary.selected, 4, "已选 4 项（含他组织/无组织/非启用中对照）");
  assert.deepEqual(
    summary.revocable.map((row) => row.id),
    ["k-team-a"],
    "仅 organization_id 为空、org_id 属本组织且启用中的团队密钥可批量吊销"
  );
  assert.equal(summary.ignored, 3);
  assert.deepEqual(
    summary.ignoredByReason,
    { revoked: 1, blocked: 0, expired: 0, unavailable: 2 },
    "他组织与无组织归其他不可用，已吊销归已吊销"
  );

  const texts = textsOf(summary);
  assert.equal(texts.confirmTitle, "一次确认变更多条吊销：1 把密钥", "确认标题按实际可吊销数量计");
  assert.ok(texts.bar.includes("已选 4 项"));
  assert.ok(texts.bar.includes("实际可吊销 1 把启用中"));
  assert.ok(texts.bar.includes("已忽略 3 把"));

  const ownOnly = summarize([ownTeam], new Set([ownTeam.id]), allowed);
  assert.deepEqual(ownOnly.revocable.map((row) => row.id), ["k-team-a"]);
  assert.equal(ownOnly.ignored, 0);
  assert.equal(textsOf(ownOnly).confirmTitle, "一次确认变更多条吊销：1 把密钥");

  // 详情写入口与列表同口径（#101 Q6④ / D-1）：组参同样使用 organization_id || org_id 回退。
  const detailPage = readSource("pages/KeyDetail.tsx");
  assert.match(
    detailPage,
    /canManageKey\(permissions,\s*\(?\s*key\.organization_id\s*\|\|\s*key\.org_id\s*\)?,\s*key\.team_id\)/,
    "KeyDetail 写入口 canManageKey 组参使用 organization_id || org_id 回退（D-1）"
  );
  assert.doesNotMatch(
    detailPage,
    /canManageKey\(permissions,\s*key\.organization_id,\s*key\.team_id\)/,
    "KeyDetail 不得再直接使用 organization_id 而忽略 org_id 回退（D-1）"
  );
});

test("AC-1 AC-3 批量条文案与阈值：统计口径、N=0 无需吊销、确认标题逐字、超 50 禁用且忽略项不占额度", () => {
  const mixed = [
    ...rowsFor("active", 6),
    ...rowsFor("revoked", 1),
    ...rowsFor("blocked", 2),
    ...rowsFor("expired", 3),
    ...rowsFor("expiry_invalid", 1),
    ...rowsFor("subject_disabled", 2),
    ...rowsFor("team_disabled", 1),
    ...rowsFor("user_missing", 1),
  ];
  const summary = summarize(mixed);
  assert.equal(summary.selected, 17);
  assert.equal(summary.revocable.length, 6);
  assert.equal(summary.ignored, 11);
  assert.deepEqual(summary.ignoredByReason, { revoked: 1, blocked: 2, expired: 4, unavailable: 4 });

  const texts = textsOf(summary);
  assert.equal(texts.showAction, true, "N>0 显示批量吊销入口");
  assert.equal(texts.disabled, false);
  assert.equal(texts.note, null, "正常范围内无提示");
  assert.equal(texts.confirmTitle, "一次确认变更多条吊销：6 把密钥", "确认卡标题逐字");
  for (const piece of [
    "已选 17 项",
    "实际可吊销 6 把启用中",
    "已忽略 11 把",
    "已吊销 1",
    "已封禁 2",
    "已过期/到期时间无效 4",
    "其他不可用 4",
  ]) {
    assert.ok(texts.bar.includes(piece), `批量条应显示「${piece}」：${texts.bar}`);
  }
  for (const text of [texts.bar, texts.confirmTitle]) {
    assert.doesNotMatch(String(text), /key\.revoke|key_revoke|key\./, "批量条与确认标题不出现内部操作名");
  }

  // 仅选已吊销/非启用中：N=0，不显示批量吊销按钮、提示无需吊销、不产生确认标题（不发起预览）。
  const none = [
    ...rowsFor("revoked", 1),
    ...rowsFor("blocked", 1),
    ...rowsFor("expired", 1),
    ...rowsFor("subject_disabled", 1),
  ];
  const noneTexts = textsOf(summarize(none));
  assert.equal(noneTexts.showAction, false, "N=0 不显示批量吊销按钮");
  assert.equal(noneTexts.confirmTitle, null, "N=0 不产生确认卡标题，不发起预览");
  assert.equal(noneTexts.disabled, true);
  assert.ok(
    noneTexts.note.includes("所选密钥中没有启用中的密钥，无需吊销"),
    `N=0 提示逐字：${noneTexts.note}`
  );
  assert.ok(noneTexts.bar.includes("已选 4 项"));
  assert.ok(noneTexts.bar.includes("实际可吊销 0 把启用中"));
  assert.ok(noneTexts.bar.includes("已忽略 4 把"));

  // 恰好 50 把启用中 + 10 个忽略项：忽略项不占额度，允许确认。
  const exactly = [...rowsFor("active", 50), ...rowsFor("revoked", 5), ...rowsFor("expired", 5)];
  const fiftySummary = summarize(exactly);
  assert.equal(fiftySummary.revocable.length, 50);
  assert.equal(fiftySummary.ignored, 10);
  const fiftyTexts = textsOf(fiftySummary);
  assert.equal(fiftyTexts.showAction, true);
  assert.equal(fiftyTexts.disabled, false, "恰好 50 把启用中不超限");
  assert.equal(fiftyTexts.note, null);
  assert.equal(fiftyTexts.confirmTitle, "一次确认变更多条吊销：50 把密钥");
  assert.ok(fiftyTexts.bar.includes("已选 60 项"));
  assert.ok(fiftyTexts.bar.includes("实际可吊销 50 把启用中"));
  assert.ok(fiftyTexts.bar.includes("已忽略 10 把"));

  // 超过 50 把启用中：按启用中计数，忽略项不占额度；提示逐字、按钮禁用、不产生确认标题。
  const over = [...rowsFor("active", 51), ...rowsFor("revoked", 3), ...rowsFor("expired", 2)];
  const overTexts = textsOf(summarize(over));
  assert.equal(overTexts.showAction, true);
  assert.equal(overTexts.disabled, true, "超过 50 把时批量吊销按钮禁用");
  assert.equal(overTexts.confirmTitle, null, "超限在预览前拦截，不产生确认标题");
  assert.ok(
    overTexts.note.includes("启用中已选 51 把，单次最多吊销 50 把，请分批操作"),
    `超限提示逐字：${overTexts.note}`
  );
  assert.equal(overTexts.note.includes("56 把"), false, "忽略项不占 50 额度，提示按启用中 51 把计");
  assert.equal(overTexts.note.includes("一份变更最多吊销"), false, "不再使用旧「一份变更最多吊销」口径");
  assert.ok(overTexts.bar.includes("已选 56 项"));
  assert.ok(overTexts.bar.includes("实际可吊销 51 把启用中"));
  assert.ok(overTexts.bar.includes("已忽略 5 把"));
});

test("AC-1 AC-3 单把过期仍可吊销、批量忽略过期；确认卡对重复吊销 key.revoke 逐项提示", () => {
  const rows = [
    { id: "k-active", status: "active", enabled: true },
    { id: "k-expired", status: "expired", enabled: true },
  ];
  const summary = summarize(rows, new Set(["k-active", "k-expired"]));
  assert.deepEqual(summary.revocable.map((row) => row.id), ["k-active"], "批量只取启用中：已过期忽略（C-1）");
  assert.equal(summary.ignoredByReason.expired, 1);

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(
    keysPage,
    /k\.status === "revoked" \? \(\s*<span[^>]*>已吊销<\/span>\s*\) :/,
    "列表行内单把入口保留：只有已吊销状态不显示吊销按钮"
  );
  assert.match(keysPage, /onClick=\{\(\) => setConfirming\(k\.id\)\}[\s\S]{0,120}?吊销/, "非已吊销状态（含已过期）行内仍可单把吊销");
  const detailPage = readSource("pages/KeyDetail.tsx");
  assert.match(detailPage, /disabled=\{!key\.enabled\}[\s\S]{0,60}?onClick=\{revoke\}/, "详情页已过期（enabled 为真）仍可单把吊销");

  const diff = readSource("components/app/ChangeDiff.tsx");
  const diffStart = diff.indexOf("export function ChangeDiff");
  assert.ok(diffStart > 0, "ChangeDiff.tsx 应有 ChangeDiff 组件");
  const diffFn = diff.slice(diffStart);
  assert.ok(diffFn.includes("已经是吊销状态，这次不产生变化"), "确认卡「改了什么」对改前已吊销的 key.revoke 逐项提示不产生变化");
  assert.match(
    diffFn,
    /change\.op\s*===\s*"key\.revoke"[\s\S]{0,200}?(?:enabled\s*===\s*false|enabled\s*!==\s*true|!\s*[\w.?]*enabled)|(?:enabled\s*===\s*false|enabled\s*!==\s*true|!\s*[\w.?]*enabled)[\s\S]{0,200}?change\.op\s*===\s*"key\.revoke"/,
    "逐项提示只在 key.revoke 且改前已吊销（before.enabled === false）时出现，启用中 key.revoke 与其他操作类型不误现"
  );
});

test("AC-1 AC-2 AC-3 页面接线：统计条、N=0 隐藏不预览、超 50 禁用、仅范围内启用中生成 key.revoke、canWrite 门控", () => {
  const keys = readSource("pages/Keys.tsx");
  const bar = readSource("components/app/BatchActionBar.tsx");

  assert.match(bar, /summary\?:\s*string/, "BatchActionBar 增加可选统计文案 prop（其他页面不受影响）");
  assert.match(bar, /summary\s*(?:\?\?|\?)/, "有统计文案时展示完整统计");
  assert.match(bar, /已选 \{count\} 项/, "其它页面保持「已选 N 项」回落");
  assert.equal(bar.includes("key.revoke"), false, "BatchActionBar 不出现内部操作名");

  const batchImport = /import\s*\{([\s\S]*?)\}\s*from\s*"@\/lib\/batch"/.exec(keys);
  assert.ok(batchImport, "Keys.tsx 从 lib/batch 引入批量纯函数");
  assert.match(batchImport[1], /summarizeBatchRevoke/, "Keys.tsx 使用 summarizeBatchRevoke");
  assert.match(batchImport[1], /batchRevokeTexts/, "Keys.tsx 使用 batchRevokeTexts");
  const sumIdx = keys.indexOf("summarizeBatchRevoke(");
  assert.ok(sumIdx >= 0, "Keys.tsx 调用 summarizeBatchRevoke");
  const scopeWindow = keys.slice(Math.max(0, sumIdx - 1200), sumIdx + 1200);
  const fallbackCallPattern =
    /canManageKey\(permissions,\s*\(?\s*(?:row|k)\.organization_id\s*\|\|\s*(?:row|k)\.org_id\s*\)?,\s*(?:row|k)\.team_id\)/;
  // D-1：组织管理员可见本组织团队密钥行（organization_id 为空、实际组织在 org_id），
  // 批量 allowed 回调与行写入口都必须用 organization_id || org_id 回退，否则页面无勾选框/行内吊销入口，
  // 与后端 _scope_problem.check_key 的 COALESCE(organization_id, team.organization_id) 范围不一致。
  assert.match(
    scopeWindow,
    fallbackCallPattern,
    "批量可吊销再叠加逐行 canManageKey 范围过滤，组参使用 organization_id || org_id 回退（#482 / D-1）"
  );
  const fallbackCalls = keys.match(new RegExp(fallbackCallPattern.source, "g")) ?? [];
  assert.ok(
    fallbackCalls.length >= 2,
    `Keys.tsx 批量 allowed 回调与行写入口两处都使用 organization_id || org_id 回退（当前 ${fallbackCalls.length} 处）`
  );
  assert.match(
    keys,
    /const canWrite = can\("key\.write"\)\s*&&\s*canManageKey\(permissions,\s*\(?\s*(?:row|k)\.organization_id\s*\|\|\s*(?:row|k)\.org_id\s*\)?,\s*(?:row|k)\.team_id\)/,
    "列表行写入口（选择框/行内吊销）canManageKey 组参使用 organization_id || org_id 回退（D-1）"
  );
  assert.doesNotMatch(
    keys,
    /canManageKey\(permissions,\s*(?:row|k)\.organization_id,\s*(?:row|k)\.team_id\)/,
    "Keys.tsx 批量与行入口不得再直接使用 organization_id 而忽略 org_id 回退（D-1）"
  );
  assert.ok(keys.indexOf("batchRevokeTexts(") >= 0, "Keys.tsx 使用 batchRevokeTexts 生成用户文案");

  const barStart = keys.indexOf("<BatchActionBar");
  assert.ok(barStart >= 0, "应有批量操作栏");
  const barCall = keys.slice(barStart, keys.indexOf("/>", barStart) + 2);
  assert.match(barCall, /summary=\{[^}]*\bbar\w*/, "批量条展示统一统计文案");
  assert.match(barCall, /note=\{[^}]*\bnote\w*/, "批量条展示提示");
  assert.match(barCall, /disabled:\s*[^,\n]*\bdisabled\w*/, "超限时批量吊销按钮禁用");
  assert.match(
    keys,
    /showAction\w*\s*\?|!\s*[\w.]*showAction|\.filter\(\(\)\s*=>\s*[\w.]*showAction\w*\)|if\s*\([\s\S]{0,60}showAction\w*/,
    "N=0 不显示批量吊销按钮（由 showAction 控制）"
  );
  assert.match(
    keys,
    /setPending\(\{[\s\S]{0,250}?title:\s*[^,\n]*\bconfirmTitle\w*/,
    "批量确认卡标题取 batchRevokeTexts 的逐字标题"
  );
  assert.match(
    keys,
    /ops:\s*[\s\S]{0,120}?\.map\(\(row\)\s*=>\s*\(\{\s*op:\s*"key\.revoke",\s*id:\s*row\.id\s*\}\)\)/,
    "只为实际可吊销行生成 key.revoke"
  );
  assert.equal(keys.includes("一份变更最多吊销"), false, "移除旧「一份变更最多吊销」提示");
  assert.equal(keys.includes('"批量吊销 " +'), false, "移除旧「批量吊销 N 把密钥」标题");

  const preBar = keys.slice(Math.max(0, barStart - 1500), barStart);
  assert.match(preBar, /canWrite/, "无 key.write 时隐藏批量吊销栏");
  assert.match(keys, /const canWrite = can\("key\.write"\) && canIssueKeys\(permissions\)/, "无 key.write 时写入口关闭");
  for (const label of ['aria-label="全选密钥"', 'aria-label={"选择密钥 "']) {
    const idx = keys.indexOf(label);
    assert.ok(idx >= 0, `应有选择框 ${label}`);
    assert.match(keys.slice(Math.max(0, idx - 900), idx), /canWrite/, `无 key.write 时隐藏 ${label}`);
  }
});

test("AC-4 对话不新增批量吊销工具或表单，两线共用 key.revoke 语义与共享确认卡", () => {
  const keys = readSource("pages/Keys.tsx");
  const chatOps = readSource("lib/chatFormOps.ts");
  const agentPanel = readSource("components/app/AgentPanel.tsx");
  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");

  assert.ok(
    chatOps.includes('key_revoke: (ctx) => ({ ops: [{ op: "key.revoke", id: ctx.pick("id") }] })'),
    "对话 key_revoke 仍产出单把 key.revoke"
  );
  assert.ok(
    chatOps.includes('key_revoke: (ctx) => "对话表单：吊销密钥 " + ctx.pick("id")'),
    "对话单把确认标题不变"
  );
  for (const [name, source] of [
    ["lib/chatFormOps.ts", chatOps],
    ["components/app/AgentPanel.tsx", agentPanel],
    ["components/app/a2ui/A2uiSurface.tsx", surface],
  ]) {
    assert.doesNotMatch(source, /批量吊销|batch.?revoke|key_revoke_ids|revoke_ids/i, `${name} 不新增批量吊销工具或表单`);
  }
  assert.equal(agentPanel.includes("BatchActionBar"), false, "对话面板不引入批量选择条");
  assert.ok(agentPanel.includes("<PlanApplyDialog"), "对话线复用共享确认卡");
  assert.ok(keys.includes("<PlanApplyDialog"), "页面线复用共享确认卡");
  assert.ok(keys.includes('op: "key.revoke"') && chatOps.includes('op: "key.revoke"'), "两线同一 key.revoke 操作");
});
