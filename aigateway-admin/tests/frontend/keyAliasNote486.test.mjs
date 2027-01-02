import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #486：维护密钥别名与备注（前端纯函数、权限夹具、源码接线与 mock fetch 行为）。
// 测试方案：docs/test/486-维护密钥别名与备注.md；设计：docs/design/486-维护密钥别名与备注.md。
// 不渲染 React：权限判定用真实矩阵 actions 夹具，页面/表单接线用源码断言；
// 页面交互与截图由人工验收（FM-18/FM-19/FM-15）覆盖。
const { canManageKey } = await import("../../src/lib/permissions.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { describeModelImpact, isIdentityChange, confirmCardReady } = await import("../../src/lib/impact.ts");

let changesModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/changes.ts", import.meta.url), "utf8")
    .replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  changesModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  changesModule = {};
}

async function loadChangeFormat() {
  // changeFormat.ts 只依赖 @/lib 与两个展示辅助；在 node 里用桩替换 ProviderLogo/dictionary 的浏览器模块导入。
  const raw = readFileSync(new URL("../../src/components/app/changeFormat.ts", import.meta.url), "utf8")
    .replace(
      /import \{[^}]*logoGlyphLabel[^}]*\} from "@\/components\/app\/ProviderLogo";/,
      "const logoGlyphLabel = (logo) => String(logo);"
    )
    .replace(
      /import \{[^}]*dictionaryKindText[^}]*\} from "@\/lib\/dictionary";/,
      "const dictionaryKindText = (value) => String(value);"
    );
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  return import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
}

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

// 时间按当前时刻相对生成，不写死绝对日期。
const pad2 = (value) => String(value).padStart(2, "0");
function utcZ(offsetMs) {
  const d = new Date(Date.now() + offsetMs);
  return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}T${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}Z`;
}
const FUTURE_Z = utcZ(30 * 86400 * 1000);
const PAST_Z = utcZ(-86400 * 1000);

// 真实权限矩阵口径（来源：server/auth/permissions.py MATRIX_ZH + evaluate(bound=True/False)）；
// 按角色取真实 actions，不得只配放行权限。
const PLATFORM_ADMIN_ACTIONS = [
  "system.read", "identity.read", "config.read", "catalog.read", "key.read",
  "usage.summary.read", "usage.events.read", "audit.read", "account.read",
  "config.write", "identity.write", "key.write", "model_catalog.write", "reload.run",
  "probe.run", "price.write", "quota.write", "alert.write", "ops.run", "account.write",
  "machine_token.write", "chat.use", "user.read", "user.write", "team.read", "team.write",
  "project.read", "project.write", "onboarding.read", "onboarding.write", "org.invite",
  "team.invite", "sso.write", "provider_balance.read",
];
const OPS_ACTIONS = [
  "system.read", "identity.read", "config.read", "catalog.read", "key.read",
  "usage.summary.read", "usage.events.read", "audit.read", "config.write",
  "model_catalog.write", "reload.run", "probe.run", "alert.write", "chat.use",
  "user.read", "team.read", "project.read", "onboarding.read", "provider_balance.read",
];
const COST_ADMIN_ACTIONS = [
  "system.read", "identity.read", "config.read", "catalog.read", "key.read",
  "usage.summary.read", "audit.read", "price.write", "quota.write", "alert.write",
  "chat.use", "user.read", "team.read", "project.read", "onboarding.read",
  "provider_balance.read",
];
const INTERNAL_READONLY_ACTIONS = [
  "system.read", "identity.read", "config.read", "catalog.read", "key.read",
  "usage.summary.read", "usage.events.read", "audit.read", "chat.use", "user.read",
  "team.read", "project.read", "onboarding.read", "provider_balance.read",
];
const INTERNAL_MEMBER_ACTIONS = [
  "identity.read", "catalog.read", "key.read", "usage.summary.read", "user.read",
  "team.read", "project.read", "team.invite",
];
const ORG_ADMIN_BIND_ACTIONS = [
  "identity.read", "catalog.read", "key.read", "usage.summary.read", "usage.events.read",
  "audit.read", "key.write", "quota.request", "user.read", "team.read", "team.write",
  "project.read", "project.write", "org.invite", "team.invite",
];
const ORG_MEMBER_BIND_ACTIONS = [
  "identity.read", "catalog.read", "key.read", "usage.summary.read", "key.write",
  "user.read", "team.read", "team.write", "project.read", "project.write", "team.invite",
];

const P = (role, actions, extra = {}) => ({ role, actions, scope: role === "platform_admin" ? null : "org", accountId: "acct-486", ...extra });

const ROLES = {
  platform_admin: P("platform_admin", PLATFORM_ADMIN_ACTIONS),
  org_admin_a: P("org_admin", ORG_ADMIN_BIND_ACTIONS, { adminOrgIds: ["org-a"], managedTeamIds: [] }),
  org_member_team_a: P("org_member", ORG_MEMBER_BIND_ACTIONS, { adminOrgIds: [], managedTeamIds: ["tm-a"] }),
  internal_member_team_a: P("internal_member", INTERNAL_MEMBER_ACTIONS, { adminOrgIds: [], managedTeamIds: ["tm-a"] }),
  ops: P("ops", OPS_ACTIONS),
  cost_admin: P("cost_admin", COST_ADMIN_ACTIONS),
  internal_readonly: P("internal_readonly", INTERNAL_READONLY_ACTIONS),
  unbound_org_admin: P("org_admin", [], { adminOrgIds: [], managedTeamIds: [] }),
  no_role: P(null, [], { adminOrgIds: [], managedTeamIds: [] }),
};

const KEYS = [
  { id: "k-a-active", organization_id: "org-a", team_id: "tm-a" },
  { id: "k-a-personal", organization_id: "org-a", team_id: null },
  { id: "k-a-other-team", organization_id: "org-a", team_id: "tm-b" },
  { id: "k-b-active", organization_id: "org-b", team_id: "tm-b" },
  { id: "k-legacy-org-id", org_id: "org-a", team_id: "tm-a" },
];

function canWriteKey(permissions, key) {
  return (
    permissions.actions.includes("key.write") &&
    canManageKey(permissions, key.organization_id || key.org_id, key.team_id)
  );
}

function responseLike(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  };
}

function withFetch(handler, fn) {
  const original = globalThis.fetch;
  globalThis.fetch = handler;
  return Promise.resolve()
    .then(fn)
    .finally(() => {
      globalThis.fetch = original;
    });
}

test("AC-1 AC-3 页面密钥详情编辑入口与对话面板按真实权限矩阵逐角色显隐", () => {
  // 真实矩阵核对：只有平台超管同时具备 chat.use 与 key.write；绑定角色只有 key.write 无 chat.use。
  assert.equal(ROLES.platform_admin.actions.includes("chat.use"), true);
  assert.equal(ROLES.platform_admin.actions.includes("key.write"), true);
  for (const name of ["org_admin_a", "org_member_team_a", "internal_member_team_a"]) {
    assert.equal(ROLES[name].actions.includes("chat.use"), false, `${name} 无 chat.use`);
  }
  for (const name of ["ops", "cost_admin", "internal_readonly"]) {
    assert.equal(ROLES[name].actions.includes("chat.use"), true, `${name} 可进对话`);
    assert.equal(ROLES[name].actions.includes("key.write"), false, `${name} 无 key.write`);
  }
  assert.equal(ROLES.org_admin_a.actions.includes("key.write"), true);
  assert.equal(ROLES.org_member_team_a.actions.includes("key.write"), true);
  assert.equal(ROLES.internal_member_team_a.actions.includes("key.write"), false);
  assert.equal(ROLES.unbound_org_admin.actions.includes("key.write"), false);

  // 页面详情编辑入口判定：key.write && canManageKey(permissions, key.organization_id || key.org_id, key.team_id)
  const keyById = Object.fromEntries(KEYS.map((key) => [key.id, key]));
  const expected = {
    platform_admin: { "k-a-active": true, "k-a-personal": true, "k-a-other-team": true, "k-b-active": true, "k-legacy-org-id": true },
    org_admin_a: { "k-a-active": true, "k-a-personal": true, "k-a-other-team": true, "k-b-active": false, "k-legacy-org-id": true },
    org_member_team_a: { "k-a-active": true, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": true },
    internal_member_team_a: { "k-a-active": false, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": false },
    ops: { "k-a-active": false, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": false },
    cost_admin: { "k-a-active": false, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": false },
    internal_readonly: { "k-a-active": false, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": false },
    unbound_org_admin: { "k-a-active": false, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": false },
    no_role: { "k-a-active": false, "k-a-personal": false, "k-a-other-team": false, "k-b-active": false, "k-legacy-org-id": false },
  };
  for (const [roleName, row] of Object.entries(expected)) {
    for (const [keyId, want] of Object.entries(row)) {
      assert.equal(
        canWriteKey(ROLES[roleName], keyById[keyId]),
        want,
        `${roleName} 对 ${keyId} 的详情编辑入口判定`
      );
    }
  }
  // 缺 key_id 或边界空值失败关闭
  assert.equal(canManageKey(ROLES.org_admin_a, null, null), false);
  assert.equal(canManageKey(ROLES.org_admin_a, "", ""), false);
  assert.equal(canManageKey(ROLES.org_member_team_a, "org-a", null), false);

  // 页面接线：KeyDetail 编辑入口按 key.write && canManageKey 门控，KeyEditSheet 只在详情页
  const keyDetail = readSource("pages/KeyDetail.tsx");
  assert.match(
    keyDetail,
    /const canWrite = can\("key\.write"\) && canManageKey\(permissions, key\.organization_id \|\| key\.org_id, key\.team_id\)/,
    "详情页编辑入口按 key.write 与绑定范围门控"
  );
  assert.match(keyDetail, /\{canWrite \? \([\s\S]{0,500}?编辑密钥/, "无写权限不显示编辑密钥入口");
  assert.match(keyDetail, /<KeyEditSheet[\s\S]{0,300}row=\{key\}/, "详情页把密钥行交给 KeyEditSheet 预填");
  const editOpenAt = keyDetail.indexOf("setEditOpen(true)");
  const canWriteAt = keyDetail.indexOf("{canWrite ? (");
  const canWriteEnd = keyDetail.indexOf(") : null}", canWriteAt);
  assert.ok(editOpenAt > canWriteAt && editOpenAt < canWriteEnd, "打开编辑抽屉的入口只在 canWrite 分支内");
  const keysPage = readSource("pages/Keys.tsx");
  assert.equal(keysPage.includes('op: "key.set_note"'), false, "列表行内不另加别名/备注快捷编辑");
  assert.equal(keysPage.includes('op: "key.set_alias"'), false, "列表行内不另加别名/备注快捷编辑");
  assert.match(keysPage, /canManageKey\(permissions, row\.organization_id \|\| row\.org_id, row\.team_id\)/, "列表行内写操作沿用范围判定");

  // 前端对话入口（Agent 面板）按 chat.use 显隐；绑定角色与内部成员不渲染
  const appShell = readSource("components/app/AppShell.tsx");
  assert.match(appShell, /const chatAllowed = permissions\.actions\.includes\("chat\.use"\)/, "对话入口只看 chat.use");
  assert.match(appShell, /showAgentToggle=\{chatAllowed\}/, "顶栏对话开关按 chat.use");
  assert.match(appShell, /\{chatAllowed \? \([\s\S]{0,600}?AgentPanelContent/, "Agent 面板仅 chat.use 角色渲染");
  const expectedChat = {
    platform_admin: true,
    org_admin_a: false,
    org_member_team_a: false,
    internal_member_team_a: false,
    ops: true,
    cost_admin: true,
    internal_readonly: true,
    unbound_org_admin: false,
  };
  for (const [roleName, want] of Object.entries(expectedChat)) {
    assert.equal(ROLES[roleName].actions.includes("chat.use"), want, `${roleName} 对话面板显隐`);
  }
});

test("AC-1 AC-2 KeyEditSheet 128/256 校验、trim、空白清空、仅发改动 op 与缺列展示", () => {
  const source = readSource("components/app/KeyEditSheet.tsx");
  const submitStart = source.indexOf("const submit =");
  assert.notEqual(submitStart, -1, "KeyEditSheet 应有 submit 实现");
  const submitBlock = source.slice(submitStart, source.indexOf("return (", submitStart));

  // 长度：备注 256、别名 128，按 Unicode 字符计（Array.from），中文可读错误
  assert.match(source, /const MAX_NOTE_CHARS = 256;/, "备注上限 256");
  assert.match(submitBlock, /const trimmedNote = note\.trim\(\);/, "备注提交前 trim");
  assert.match(submitBlock, /const trimmedAlias = alias\.trim\(\);/, "别名提交前 trim");
  assert.match(
    submitBlock,
    /if \(Array\.from\(trimmedNote\)\.length > MAX_NOTE_CHARS\) \{[\s\S]{0,120}setFieldErrors\(\{ note: "备注最长 " \+ MAX_NOTE_CHARS \+ " 个字" \}\);/,
    "备注超限中文可读错误"
  );
  assert.match(
    submitBlock,
    /if \(Array\.from\(trimmedAlias\)\.length > 128\) nextErrors\.alias = "密钥别名最长 128 字";/,
    "别名超限中文可读错误"
  );
  assert.doesNotMatch(submitBlock, /\.length > (?:128|256)(?!\s*\)?)/, "不得用 UTF-16 长度误判 Unicode 字符数");

  // 只对改动字段发 op；trim 后空白传 null 按清空；不改动不发 op
  assert.match(submitBlock, /const ops: Record<string, unknown>\[\] = \[\];/);
  assert.match(
    submitBlock,
    /if \(trimmedNote !== \(row\.note \?\? ""\)\) \{\s*ops\.push\(\{ op: "key\.set_note", id: row\.id, note: trimmedNote \|\| null \}\);/,
    "仅备注改动才发 key.set_note，空白传 null"
  );
  assert.match(
    submitBlock,
    /if \(row\.key_alias !== undefined && trimmedAlias !== \(row\.key_alias \?\? ""\)\) \{\s*ops\.push\(\{ op: "key\.set_alias", id: row\.id, key_alias: trimmedAlias \|\| null \}\);/,
    "仅别名改动且库有该列才发 key.set_alias，空白传 null"
  );
  assert.equal(submitBlock.match(/op: "key\.set_note"/g)?.length, 1, "key.set_note 只发一条");
  assert.equal(submitBlock.match(/op: "key\.set_alias"/g)?.length, 1, "key.set_alias 只发一条");
  assert.match(submitBlock, /if \(ops\.length > 0\) onSubmit\(ops\);/, "无改动不调用 onSubmit");

  // 缺 key_alias 列隐藏别名输入框；缺 note 列仍显示空备注框（row?.note ?? ""）
  assert.match(
    source,
    /\{row\?\.key_alias !== undefined \? \(\s*<FormField id="key-edit-alias"[\s\S]{0,500}?\) : null\}/,
    "缺 key_alias 列时隐藏别名输入框"
  );
  assert.equal(source.match(/FormField id="key-edit-alias"/g)?.length, 1, "别名输入框只在 key_alias 列存在时渲染一次");
  assert.match(source, /note: row\?\.note \?\? ""/, "缺 note 列按空串预填（显示空备注框）");
  assert.match(source, /alias: row\?\.key_alias \?\? ""/, "别名预填当前值，缺列由显隐分支兜底");
  assert.match(source, /<FormField id="key-edit-note" label="备注（可选）"[\s\S]{0,400}?id="key-edit-note"/, "备注输入框始终渲染");
  assert.doesNotMatch(source, /row\?\.note !== undefined \?/, "缺 note 列不隐藏备注框");
  assert.match(source, /help=\{"最长 " \+ MAX_NOTE_CHARS \+ " 个字；留空清空。"\}/, "备注帮助说明留空清空");
  assert.match(source, /help="给人看的短标签，最长 128 字；留空清空。"/, "别名帮助说明留空清空");
  assert.match(source, /if \(!open\) return;/, "抽屉关闭只重置表单，不产出变更");
});

test("AC-1 AC-2 对话 key_set_note / key_set_alias 表单字段、预填、trim、空白清空与既有表单不回归", async () => {
  const noteOutcome = await buildChatFormOutcome(
    "plan_key_set_note",
    { id: "k-1", note: " 新备注 " },
    {},
    deps
  );
  assert.deepEqual(noteOutcome, {
    type: "pending",
    title: "对话表单：修改密钥备注 k-1",
    ops: [{ op: "key.set_note", id: "k-1", note: "新备注" }],
  });
  const aliasOutcome = await buildChatFormOutcome(
    "plan_key_set_alias",
    { id: "k-1", key_alias: " 新别名 " },
    {},
    deps
  );
  assert.deepEqual(aliasOutcome, {
    type: "pending",
    title: "对话表单：修改密钥别名 k-1",
    ops: [{ op: "key.set_alias", id: "k-1", key_alias: "新别名" }],
  });

  // 仅空白按清空写 null；空串/缺字段同样 null
  for (const blank of ["   ", "\t \t", "", undefined, null]) {
    const note = await buildChatFormOutcome("plan_key_set_note", { id: "k-1", note: blank }, {}, deps);
    assert.deepEqual(note.ops, [{ op: "key.set_note", id: "k-1", note: null }], `备注空白清空：${JSON.stringify(blank)}`);
    const alias = await buildChatFormOutcome("plan_key_set_alias", { id: "k-1", key_alias: blank }, {}, deps);
    assert.deepEqual(alias.ops, [{ op: "key.set_alias", id: "k-1", key_alias: null }], `别名空白清空：${JSON.stringify(blank)}`);
  }
  // 缺 id 拒绝，不落库不出空表
  assert.deepEqual(await buildChatFormOutcome("plan_key_set_note", { note: "x" }, {}, deps), {
    type: "notice",
    text: "要给密钥编号",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_key_set_alias", { key_alias: "x" }, {}, deps), {
    type: "notice",
    text: "要给密钥编号",
  });
  // Unicode 字符原样保留（长度边界由服务端 validation.py 与网关 validate.rs 同口径校验）
  const emoji256 = "😀".repeat(256);
  const chinese128 = "汉".repeat(128);
  assert.deepEqual(
    (await buildChatFormOutcome("plan_key_set_note", { id: "k-1", note: emoji256 }, {}, deps)).ops,
    [{ op: "key.set_note", id: "k-1", note: emoji256 }]
  );
  assert.deepEqual(
    (await buildChatFormOutcome("plan_key_set_alias", { id: "k-1", key_alias: chinese128 }, {}, deps)).ops,
    [{ op: "key.set_alias", id: "k-1", key_alias: chinese128 }]
  );
  // 只产出对应 op，不夹带其他字段
  const noteOnly = await buildChatFormOutcome("plan_key_set_note", { id: "k-1", note: "备注", key_alias: "别名" }, {}, deps);
  assert.deepEqual(noteOnly.ops, [{ op: "key.set_note", id: "k-1", note: "备注" }]);
  const aliasOnly = await buildChatFormOutcome("plan_key_set_alias", { id: "k-1", key_alias: "别名", note: "备注" }, {}, deps);
  assert.deepEqual(aliasOnly.ops, [{ op: "key.set_alias", id: "k-1", key_alias: "别名" }]);

  // 既有密钥写表单不回归
  assert.deepEqual(
    (await buildChatFormOutcome("plan_key_revoke", { id: "k-1" }, {}, deps)).ops,
    [{ op: "key.revoke", id: "k-1" }]
  );
  assert.deepEqual(
    (await buildChatFormOutcome("plan_key_block", { id: "k-1" }, {}, deps)).ops,
    [{ op: "key.block", id: "k-1" }]
  );
  assert.deepEqual(
    (await buildChatFormOutcome("plan_key_unblock", { id: "k-1" }, {}, deps)).ops,
    [{ op: "key.unblock", id: "k-1" }]
  );
  assert.deepEqual(
    (await buildChatFormOutcome("plan_key_delete", { id: "k-1" }, {}, deps)).ops,
    [{ op: "key.delete", id: "k-1" }]
  );
  const clearedExpiry = await buildChatFormOutcome("plan_key_set_expiry", { id: "k-1", expires_at: "  " }, {}, deps);
  assert.deepEqual(clearedExpiry.ops, [{ op: "key.set_expiry", id: "k-1", expires_at: null }]);
  const pastExpiry = await buildChatFormOutcome("plan_key_set_expiry", { id: "k-1", expires_at: PAST_Z }, {}, deps);
  assert.equal(pastExpiry.type, "notice");

  // 对话表单接线：AgentPanel 提交前走服务端完整字段校验，样式与页面共用共享表单
  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /validateForm\(actionKind, values\)/, "对话表单提交前走 /api/forms/validate");
  const chatFormOps = readSource("lib/chatFormOps.ts");
  assert.match(chatFormOps, /key_set_note: keySetNote/, "对话表单 key_set_note 已登记");
  assert.match(chatFormOps, /key_set_alias: keySetAlias/, "对话表单 key_set_alias 已登记");
  assert.match(chatFormOps, /"对话表单：修改密钥备注 " \+ ctx\.pick\("id"\)/, "备注表单标题");
  assert.match(chatFormOps, /"对话表单：修改密钥别名 " \+ ctx\.pick\("id"\)/, "别名表单标题");
  assert.doesNotMatch(chatFormOps, /key_set_(?:note|alias)_batch|batch_key_set/, "不新增对话批量工具");
});

test("AC-1 AC-2 预览差异仅改动字段、模型组不涉及，纯别名备注不走二次验证、同文档含敏感项按服务端要求二次验证", async () => {
  // changeFormat 展示：仅改动字段、空值显示「—」
  const changeFormat = await loadChangeFormat();
  assert.equal(changeFormat.fieldLabel("note", "key.set_note"), "备注");
  assert.equal(changeFormat.fieldLabel("key_alias", "key.set_alias"), "密钥别名");
  assert.equal(changeFormat.operationLabel("key.set_note"), "密钥备注 修改");
  assert.equal(changeFormat.operationLabel("key.set_alias"), "密钥别名 修改");
  assert.equal(changeFormat.formatValue("note", null, "key.set_note"), "—");
  assert.equal(changeFormat.formatValue("key_alias", "可见别名", "key.set_alias"), "可见别名");
  assert.equal(changeFormat.formatValue("note", "", "key.set_note"), "—");
  const before = { id: "k-1", note: "旧备注", key_alias: "旧别名", allowed_models: [] };
  const afterNote = { id: "k-1", note: "新备注", key_alias: "旧别名", allowed_models: [] };
  assert.deepEqual(changeFormat.changedFields(before, afterNote, "key.set_note"), ["note"], "只显示改动的备注字段");
  const afterAlias = { id: "k-1", note: "旧备注", key_alias: "新别名", allowed_models: [] };
  assert.deepEqual(changeFormat.changedFields(before, afterAlias, "key.set_alias"), ["key_alias"], "只显示改动的别名字段");
  assert.deepEqual(changeFormat.changedFields(before, before, "key.set_note"), [], "未改动不显示差异");

  // 影响面：密钥变更不涉及模型组；三项齐全可确认
  assert.equal(isIdentityChange(["key.set_note"]), true);
  assert.equal(isIdentityChange(["key.set_alias"]), true);
  assert.equal(isIdentityChange(["key.set_note", "key.set_expiry"]), true);
  const impact = {
    available: true,
    model_groups: [],
    organizations: [{ org_id: "org-a" }],
    key_ops: [{ op: "key.set_alias", id: "k-1" }],
  };
  const modelLine = describeModelImpact(impact, [{ op: "key.set_alias" }]);
  assert.match(modelLine, /^不涉及/, "模型组显示不涉及");
  assert.equal(
    confirmCardReady("1 条——key.set_alias k-1", modelLine, "不需要重载"),
    true,
    "改了什么/模型组/重载三项齐全可确认"
  );

  // 页面与对话共用 PlanApplyDialog：二次验证只按服务端 reauth.required 触发，前端不硬编码敏感清单
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /setReauthRequired\(Boolean\(res\.reauth\?\.required\)\)/, "是否二次验证由服务端 plan 响应决定");
  assert.match(dialog, /if \(needReauth\) \{[\s\S]{0,400}?reauthForChange\(usableToken, password\)/, "仅 needReauth 时调二次验证");
  assert.match(dialog, /applyChange\(\s*usableToken,[\s\S]{0,200}?proof\s*\)/, "二次验证凭证随 apply 传入");
  assert.doesNotMatch(dialog, /key\.set_note|key\.set_alias/, "前端不维护别名/备注敏感操作清单");
  const changesSource = readSource("lib/changes.ts");
  assert.doesNotMatch(changesSource, /SENSITIVE_CHANGE_OPS|key\.set_note|key\.set_alias/, "changes.ts 不硬编码敏感操作清单");

  // mock fetch：plan 响应原样透传 reauth；纯别名/备注不要求二次验证，不带 X-Reauth-Token；
  // 同文档含敏感项时按服务端要求先 reauth 再带 X-Reauth-Token 应用。
  const calls = [];
  await withFetch(
    async (url, options = {}) => {
      calls.push({ url: String(url), options });
      if (String(url).endsWith("/api/change/plan")) {
        const body = JSON.parse(options.body || "{}");
        const sensitive = (body.ops || []).some((op) => op.op === "key.set_expiry");
        return responseLike(200, {
          change_id: "c_test_486",
          report: { ok: true, changes: body.ops.map((op) => ({ op: op.op, id: op.id, before: {}, after: {} })), reload_required: false },
          impact,
          confirm: { what: "1 条——key.set_alias k-1", model_groups: modelLine, reload: "不需要重载", confirmable: true, missing: [] },
          change_token: "token_486",
          exit_code: 0,
          reauth: { required: sensitive, ops: sensitive ? ["key.set_expiry"] : [], ttl_seconds: 300 },
        });
      }
      if (String(url).endsWith("/api/auth/reauth")) {
        return responseLike(200, { ok: true, reauth_token: "proof_486", expires_in: 300 });
      }
      if (String(url).endsWith("/api/change/apply")) {
        return responseLike(200, { change_id: "c_test_486", exit_code: 0, report: { ok: true, changes: [], notes: [] }, reload: { called: false, ok: null, detail: null }, detail: null });
      }
      return responseLike(404, { error: "not_found" });
    },
    async () => {
      assert.equal(typeof changesModule.planChange, "function", "changes.ts 应导出 planChange");
      assert.equal(typeof changesModule.reauthForChange, "function", "changes.ts 应导出 reauthForChange");
      assert.equal(typeof changesModule.applyChange, "function", "changes.ts 应导出 applyChange");

      const purePlan = await changesModule.planChange([{ op: "key.set_alias", id: "k-1", key_alias: "新别名" }], "编辑密钥");
      assert.equal(purePlan.reauth.required, false);
      assert.deepEqual(purePlan.reauth.ops, []);
      assert.equal(purePlan.change_token, "token_486");
      const pureApplied = await changesModule.applyChange(purePlan.change_token);
      assert.equal(pureApplied.exit_code, 0);
      const applyCall = calls.find((call) => call.url.endsWith("/api/change/apply"));
      assert.equal(applyCall.options.headers?.["X-Reauth-Token"], undefined, "纯别名/备注 apply 不带二次验证凭证");

      calls.length = 0;
      const sensitivePlan = await changesModule.planChange(
        [
          { op: "key.set_note", id: "k-1", note: "组合备注" },
          { op: "key.set_expiry", id: "k-1", expires_at: FUTURE_Z },
        ],
        "编辑密钥"
      );
      assert.equal(sensitivePlan.reauth.required, true);
      assert.deepEqual(sensitivePlan.reauth.ops, ["key.set_expiry"]);
      const proof = await changesModule.reauthForChange(sensitivePlan.change_token, "StrongPassw0rd!486");
      assert.equal(proof, "proof_486");
      const reauthCall = calls.find((call) => call.url.endsWith("/api/auth/reauth"));
      assert.deepEqual(JSON.parse(reauthCall.options.body), {
        change_token: "token_486",
        password: "StrongPassw0rd!486",
      });
      await changesModule.applyChange(sensitivePlan.change_token, undefined, proof);
      const sensitiveApply = calls.find((call) => call.url.endsWith("/api/change/apply"));
      assert.equal(sensitiveApply.options.headers?.["X-Reauth-Token"], "proof_486", "同文档含敏感项时随 apply 带二次验证凭证");
    }
  );
});

test("AC-1 AC-2 KeyDetail 详情展示缺省「—」、列表展示别名/备注与对话预填同一字段口径", () => {
  const keyDetail = readSource("pages/KeyDetail.tsx");
  assert.match(keyDetail, /<dt className="text-faint">别名<\/dt><dd className="mt-0\.5 text-ink-2">\{key\.key_alias \|\| "—"\}<\/dd>/, "详情别名空值显示「—」");
  assert.match(keyDetail, /<dt className="text-faint">备注<\/dt><dd className="mt-0\.5 text-ink-2">\{key\.note \|\| "—"\}<\/dd>/, "详情备注空值显示「—」");
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /\{k\.key_alias \? <div className="truncate text-\[length:var\(--text-table\)\] text-ink-2">\{k\.key_alias\}<\/div> : null\}/, "列表缺 key_alias 列或空值不渲染别名");
  assert.match(keysPage, /if \(!summary && !k\.note\) return null;/, "列表备注为空不渲染");
  assert.match(keysPage, /\{k\.note \? <span className="text-ink-2">\{k\.note\}<\/span> : null\}/, "列表展示备注");

  // 页面与对话预填同一字段：备注/key_alias 与服务器预填字段同名
  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(editSheet, /note: row\?\.note \?\? ""/, "页面备注预填 row.note");
  assert.match(editSheet, /alias: row\?\.key_alias \?\? ""/, "页面别名预填 row.key_alias");
  const chatFormOps = readSource("lib/chatFormOps.ts");
  assert.match(chatFormOps, /note: ctx\.pick\("note"\) \|\| null/, "对话备注取同名字段");
  assert.match(chatFormOps, /key_alias: ctx\.pick\("key_alias"\) \|\| null/, "对话别名取同名字段");
  // 两线都走共享确认卡与 /api/change/plan|apply
  const keyDetailPage = readSource("pages/KeyDetail.tsx");
  assert.match(keyDetailPage, /<PlanApplyDialog[\s\S]{0,400}ops=\{pending\?\.ops \?\? null\}/, "页面预览与应用走共享 PlanApplyDialog");
  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /PlanApplyDialog/, "对话写表单确认后走同一 PlanApplyDialog");
});
