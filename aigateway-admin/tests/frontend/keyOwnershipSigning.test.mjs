import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

// 议题 #248：按新身份模型四类归属签发密钥（页面 / 对话双线、确认卡展示、A2UI 归属列）。
// 设计：不需要设计（Issue #248 正文设计栏已确认口径与小缺口①~④）。
const stubs = {
  "provider-logo": "export const logoGlyphLabel = (value) => value;",
  dictionary: "export const dictionaryKindText = (value) => value;",
  endpoints: "export const modalityLabel = {}; export const protocolLabel = {};",
};

function stubFor(specifier, context) {
  const parent = String(context?.parentURL || "");
  // 只拦 changeFormat.ts 的展示依赖，避免影响其他前端测试对真实 endpoints.ts 的断言
  if (!parent.endsWith("/src/components/app/changeFormat.ts")) return null;
  const text = String(specifier);
  if (text.endsWith("ProviderLogo") || text.includes("/ProviderLogo.")) return "provider-logo";
  if (text.endsWith("dictionary") || text.includes("/lib/dictionary.")) return "dictionary";
  if (text.endsWith("endpoints") || text.includes("/lib/endpoints.")) return "endpoints";
  return null;
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    const key = stubFor(specifier, context);
    if (key) return { url: "stub:" + key, shortCircuit: true };
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.startsWith("stub:")) {
      return { format: "module", source: stubs[url.slice(5)], shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { changedFields, fieldLabel, formatValue } = await import("../../src/components/app/changeFormat.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-2/缺口① 对话 key_create 识别服务账号 true/1 两种口径并保留四类平铺字段", async () => {
  const personal = await buildChatFormOutcome(
    "plan_key_create",
    { user_id: "u-1", organization_id: "org-1", note: "个人密钥" },
    {},
    deps
  );
  assert.equal(personal.type, "pending");
  assert.deepEqual(personal.ops[0], { op: "key.create", user_id: "u-1", organization_id: "org-1", note: "个人密钥" });

  const teamMember = await buildChatFormOutcome(
    "plan_key_create",
    { user_id: "u-1", team_id: "tm-1", organization_id: "org-1", project_id: "p-1" },
    {},
    deps
  );
  assert.equal(teamMember.type, "pending");
  assert.deepEqual(teamMember.ops[0], {
    op: "key.create",
    user_id: "u-1",
    team_id: "tm-1",
    organization_id: "org-1",
    project_id: "p-1",
  });

  // A2UI 复选框点击产出 "true" / "false"；预填与直接调用沿用 "1" / "0"，两种口径都必须落 service_account=true
  for (const flag of ["true", "1"]) {
    const outcome = await buildChatFormOutcome(
      "plan_key_create",
      { team_id: "tm-1", service_account: flag },
      {},
      deps
    );
    assert.equal(outcome.type, "pending", `service_account=${flag}`);
    assert.equal(outcome.ops[0].op, "key.create");
    assert.equal(outcome.ops[0].service_account, true, `service_account=${flag} 应勾成团队服务账号`);
    assert.equal(outcome.ops[0].team_id, "tm-1");
    assert.equal("user_id" in outcome.ops[0], false, "服务账号不填用户");
  }
  for (const flag of ["false", "0", ""]) {
    const outcome = await buildChatFormOutcome(
      "plan_key_create",
      { team_id: "tm-1", service_account: flag },
      {},
      deps
    );
    assert.equal(outcome.type, "pending", `service_account=${flag}`);
    assert.equal("service_account" in outcome.ops[0], false, `service_account=${flag} 不应落服务账号`);
  }

  const independentTeam = await buildChatFormOutcome(
    "plan_key_create",
    { team_id: "tm-free", organization_id: "org-1", service_account: "true" },
    {},
    deps
  );
  assert.equal(independentTeam.type, "pending");
  assert.deepEqual(independentTeam.ops[0], {
    op: "key.create",
    team_id: "tm-free",
    organization_id: "org-1",
    service_account: true,
  });

  const agent = await buildChatFormOutcome(
    "plan_key_create",
    { agent_id: "agent-1", organization_id: "org-1" },
    {},
    deps
  );
  assert.equal(agent.type, "pending");
  assert.deepEqual(agent.ops[0], { op: "key.create", organization_id: "org-1", agent_id: "agent-1" });

  // 非法归属组合不在这里吞掉或改写成合法组合：平铺字段原样交给共享预览校验，成功落库只由 /api/change/apply 决定
  const illegal = [
    { user_id: "u-1", team_id: "tm-1", service_account: "true" },
    { service_account: "true" },
    { agent_id: "agent-1" },
    { user_id: "u-1", team_id: "tm-1", organization_id: "org-2" },
  ];
  for (const values of illegal) {
    const outcome = await buildChatFormOutcome("plan_key_create", values, {}, deps);
    assert.equal(outcome.type, "pending", JSON.stringify(values));
    assert.equal(outcome.ops.length, 1);
    assert.equal(outcome.ops[0].op, "key.create");
    assert.equal("secret" in outcome, false, "预览结果不携带明文");
  }
  const withUser = await buildChatFormOutcome(
    "plan_key_create",
    { user_id: "u-1", team_id: "tm-1", service_account: "true" },
    {},
    deps
  );
  assert.equal(withUser.ops[0].user_id, "u-1", "服务账号同时带用户必须原样交预览拒绝，不能被前端静默删字段");

  // 平铺字段契约：不新增 grant_type 归属类型联动字段
  const opsSource = readSource("lib/chatFormOps.ts");
  assert.doesNotMatch(opsSource, /grant_type/, "对话线保持平铺字段，不新增 grant_type");
  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /set\(value === "true" \? "false" : "true"\)/, "A2UI 复选框产出 true/false 文案");
});

test("AC-1/AC-2/缺口② 确认卡归属字段中文名、服务账号布尔文案与旧词主体清理", () => {
  const labelExpectations = {
    user_id: /用户/,
    team_id: /团队/,
    organization_id: /组织/,
    agent_id: /Agent/,
    owner_project_id: /项目/,
    project_id: /项目/,
    service_account: /服务账号/,
  };
  for (const [field, pattern] of Object.entries(labelExpectations)) {
    const label = fieldLabel(field, "key.create");
    assert.notEqual(label, field, `${field} 应有中文名而不是原样字段名`);
    assert.match(label, pattern, `${field} 中文名`);
  }

  const serviceAccountOn = formatValue("service_account", true, "key.create");
  const serviceAccountOff = formatValue("service_account", false, "key.create");
  assert.notEqual(serviceAccountOn, "启用", "服务账号勾选不能显示成通用布尔「启用」");
  assert.notEqual(serviceAccountOff, "停用", "非服务账号不能显示成通用布尔「停用」");
  assert.match(serviceAccountOn, /是|服务账号/);
  assert.match(serviceAccountOff, /否|普通|非/);

  const after = {
    id: "vk-1",
    tenant_id: "t1",
    enabled: true,
    key_prefix: "agw-test",
    user_id: "u-1",
    team_id: "tm-1",
    organization_id: "org-1",
    owner_project_id: "p-1",
    agent_id: null,
    service_account: true,
    expires_at: null,
  };
  const fields = changedFields(null, after, "key.create");
  for (const field of ["user_id", "team_id", "organization_id", "owner_project_id", "service_account"]) {
    assert.ok(fields.includes(field), `确认卡差异应列出 ${field}: ${fields.join(",")}`);
  }
  assert.equal(formatValue("user_id", "u-1", "key.create"), "u-1");
  assert.equal(formatValue("expires_at", null, "key.create"), "—");

  const diff = readSource("components/app/ChangeDiff.tsx");
  assert.equal(diff.includes("在主体 "), false, "确认卡 key.create 行必须替掉旧词「主体」");
  for (const field of ["user_id", "team_id", "owner_project_id", "agent_id", "organization_id", "service_account"]) {
    assert.ok(diff.includes(field), `ChangeDiff 应用 changes[].after 已有字段 ${field} 展示归属`);
  }
  assert.match(diff, /keyTypeOf|keyTypeText|归属类型/, "确认卡展示归属类型");
  assert.match(diff, /不需要重载/, "签发确认卡保留不需要重载文案");
});

test("AC-1/AC-2/缺口③ 页面列表组织回退 org_id 且详情沿用回退", () => {
  const keysPage = readSource("pages/Keys.tsx");
  assert.ok(
    /k\.organization_id\s*(\|\||\?\?)\s*k\.org_id/.test(keysPage),
    "对话线团队密钥未显式填组织时列表组织行要回退 org_id"
  );
  const detail = readSource("pages/KeyDetail.tsx");
  assert.ok(
    /key\.organization_id\s*(\|\||\?\?)\s*key\.org_id/.test(detail),
    "详情页组织回退保持不回归"
  );
});

test("AC-1 页面签发表单四类归属与候选过滤接线（历史守卫）", () => {
  const sheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(sheet, /GRANT_TYPES: GrantType\[\] = \["personal", "team_member", "service_account", "agent"\]/);
  assert.match(sheet, /GRANT_LABEL: Record<GrantType, string> = \{[^}]*个人密钥[^}]*团队成员密钥[^}]*团队服务账号[^}]*Agent 密钥/s);
  assert.match(sheet, /service_account: grantType === "service_account" \? "true" : "false"/, "服务账号复选框按归属类型落值");
  assert.match(sheet, /service_account: grantType === "service_account"/, "keyCreateOp 按归属类型写 service_account");
  assert.match(sheet, /selectedUser\.team_ids\.includes\(team\.id\)/, "团队成员只列用户已加入的启用团队");
  assert.match(sheet, /projects\.filter\(\(project\) => project\.team_id === teamId\)/, "项目只列所选团队的项目");
  assert.match(sheet, /const effectiveOrgId = teamOrgId \|\| organizationId;/, "团队有组织时继承，独立团队补选组织");
  assert.match(sheet, /grantType === "personal" \? \(\s*<FormField id="key-organization"/, "个人归属只选用户与组织，不渲染团队/项目字段");
  assert.match(
    sheet,
    /grantType === "team_member" \|\| grantType === "service_account" \? \(\s*<FormField id="key-project"/,
    "项目字段只对团队成员/服务账号渲染，个人与 Agent 不支持项目"
  );
  assert.match(sheet, /只能选该用户已加入的启用团队/, "团队成员跨团队在前端校验阶段被拒");
  assert.match(sheet, /项目必须属于已选团队/, "跨团队项目在前端校验阶段被拒");
  assert.match(sheet, /服务账号必须选一个团队/);
  assert.match(sheet, /独立团队要先给密钥选一个所属组织/);
  assert.match(sheet, /admin migrate --keys/, "老库缺新归属模型时提示迁移并拦截提交");
});

