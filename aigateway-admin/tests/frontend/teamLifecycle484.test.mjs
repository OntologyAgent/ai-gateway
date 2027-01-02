import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks, stripTypeScriptTypes } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #484：团队生命周期、模型上限与停用失败关闭（前端提示、快照展示、表单与确认卡接线）。
// 测试方案：docs/test/484-团队生命周期模型上限与停用失败关闭.md
const permissionsModule = await import("../../src/lib/permissions.ts");
const identity = await import("../../src/lib/identity.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

// changeFormat.ts 依赖 TSX 组件与 import.meta.env；纯函数测试剥掉 import 后用桩加载。
const changeFormatSource = readSource("components/app/changeFormat.ts")
  .replace(/^import .*from "@\/lib\/endpoints";$/m, "const modalityLabel = {}; const protocolLabel = {};")
  .replace(/^import .*from "@\/components\/app\/ProviderLogo";$/m, "const logoGlyphLabel = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/keys";$/m, "const orgKindLabel = {}; const subjectKindLabel = {};")
  .replace(/^import .*from "@\/lib\/dictionary";$/m, "const dictionaryKindText = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/time";$/m, "const utcStamp = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/money";$/m, "const formatMicrosAmount = (value) => String(value);");
const changeFormat = await import(
  "data:text/javascript;base64," +
    Buffer.from(stripTypeScriptTypes(changeFormatSource, { mode: "strip" })).toString("base64")
);

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-4 团队详情未找到提示：identity.ts 映射 team_not_found 为中文且 TeamDetail 按错误码展示并保留重试", () => {
  assert.deepEqual(
    identity.identityErrorText("team_not_found"),
    ["未找到该团队", "该团队不存在，或当前账号无权查看。"],
    "identity.ts 的 IDENTITY_ERRORS 应补 team_not_found 中文映射（标题 + 说明）"
  );
  assert.deepEqual(
    identity.identityErrorText("user_not_found"),
    ["未找到该用户", "该用户不存在，或当前账号无权查看。"],
    "既有用户未找到映射保持不变"
  );
  assert.equal(identity.identityErrorText("unknown_code_484"), null);

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(
    teamDetail,
    /import\s*\{[^}]*identityErrorText[^}]*\}\s*from\s*"@\/lib\/identity"/,
    "团队详情从 identity.ts 引入错误码中文映射"
  );
  assert.match(teamDetail, /identityErrorText\([^)]*code/, "团队详情按接口错误码取中文标题与说明");
  assert.match(teamDetail, /\.code\b/, "团队详情错误态保留接口错误码，不能只保留 message 成为原始错误码文本");
  assert.match(teamDetail, /title=\{errorTitle\}/, "错误态标题使用映射后的标题");
  assert.match(teamDetail, /description=\{errorDescription\}/, "错误态说明使用映射后的说明");
  assert.match(teamDetail, /onRetry=\{load\}/, "团队详情错误态保留重试");
  const errorReturn = /if \(error \|\| !data\) return([\s\S]{0,400}?);/.exec(teamDetail);
  assert.ok(errorReturn, "团队详情应有错误态渲染分支");
  assert.equal(
    /\bid\b/.test(errorReturn[1]),
    false,
    "团队详情 404 错误态只展示中文标题与说明，不展示路由里的团队编号"
  );
});

test("AC-4 删除快照展示：team_alias/models 中文标签、独立团队/不限/无取值与 Changes 展开快照兼容旧行", () => {
  const { fieldLabel, formatValue } = changeFormat;
  assert.equal(fieldLabel("team_alias", "team.delete"), "别名");
  assert.equal(fieldLabel("models", "team.delete"), "模型上限");
  assert.equal(formatValue("organization_id", null, "team.delete"), "独立团队");
  assert.equal(formatValue("models", null, "team.delete"), "不限");
  assert.equal(formatValue("models", [], "team.delete"), "无");
  assert.equal(formatValue("models", ["m-alpha", "m-beta"], "team.delete"), "m-alpha、m-beta");
  assert.equal(formatValue("enabled", true, "team.delete"), "启用");
  assert.equal(formatValue("enabled", false, "team.delete"), "停用");

  const changesLib = readSource("lib/changes.ts");
  assert.match(
    changesLib,
    /snapshot\??:\s*Record<string,\s*unknown>/,
    "变更差异条目的类型应包含可选 snapshot（旧审计行没有该键）"
  );
  const changes = readSource("pages/Changes.tsx");
  const diffStart = changes.indexOf("function DiffPanel");
  assert.ok(diffStart >= 0, "Changes.tsx 应保留 DiffPanel 展开组件");
  const diffPanel = changes.slice(diffStart);
  assert.match(diffPanel, /snapshot/, "Changes.tsx 展开差异时展示 team.delete 快照字段");
  assert.match(
    diffPanel,
    /(change\.snapshot|\.snapshot)/,
    "Changes.tsx 仅在条目带 snapshot 时展示，旧审计行无 snapshot 保持旧展示"
  );
  assert.match(
    diffPanel,
    /fieldLabel\(|formatValue\(/,
    "快照展示复用变更记录的中文字段标签与取值格式化"
  );
});

test("AC-1/AC-2 团队表单与对话表单：新建/编辑字段、模型上限保留与清空、缺必填项校验", async () => {
  const sheet = readSource("components/app/TeamFormSheet.tsx");
  assert.match(sheet, /op:\s*"team\.upsert"/, "页面团队表单提交 team.upsert");
  assert.match(sheet, /organization_id:\s*organizationId \|\| null/, "沿用所属组织留空为独立团队");
  assert.match(sheet, /name:\s*trimmedName \|\| null/);
  assert.match(sheet, /team_alias:\s*teamAlias\.trim\(\) \|\| null/);
  assert.match(sheet, /description:\s*trimmedDesc \|\| null/);
  assert.match(sheet, /canModels = !editing \|\| team\.models !== undefined/, "旧库无 models 列时不提交模型上限");
  assert.match(
    sheet,
    /modelsText\.trim\(\) \|\| \(editing && team\.models !== undefined\)/,
    "编辑既有团队时不改输入保留原上限，清空输入提交空名单清空"
  );
  assert.match(sheet, /modelsText\.split\(","\)/, "模型上限按逗号拆分");
  assert.match(sheet, /ID_RE\.test\(trimmedId\)/, "团队编号必填与格式校验");
  assert.match(sheet, /独立团队（不挂组织）/, "所属组织下拉保留独立团队选项");
  for (const label of ["展示名", "别名", "简介", "可用模型"]) {
    assert.ok(sheet.includes(label), `团队表单字段标签 ${label} 存在`);
  }

  const upsert = await buildChatFormOutcome(
    "plan_team_upsert",
    {
      id: "tm-chat-1",
      organization_id: "org-a",
      name: "对话团队",
      team_alias: "chat",
      description: "简介",
      models: "m-alpha, m-beta",
      enabled: "true",
    },
    { models_supported: "1" },
    deps
  );
  assert.equal(upsert.type, "pending", JSON.stringify(upsert));
  assert.deepEqual(upsert.ops, [{
    op: "team.upsert",
    id: "tm-chat-1",
    organization_id: "org-a",
    name: "对话团队",
    team_alias: "chat",
    description: "简介",
    enabled: true,
    models: ["m-alpha", "m-beta"],
  }]);

  const clear = await buildChatFormOutcome(
    "plan_team_upsert",
    { id: "tm-chat-1", organization_id: "org-a", name: "对话团队", models: "", enabled: "true" },
    { models_supported: "1" },
    deps
  );
  assert.equal(clear.type, "pending", JSON.stringify(clear));
  assert.deepEqual(clear.ops[0].models, [], "清空输入提交空名单清空模型上限");

  const oldDb = await buildChatFormOutcome(
    "plan_team_upsert",
    { id: "tm-chat-1", organization_id: "org-a", name: "对话团队", models: "", enabled: "true" },
    { models_supported: "0" },
    deps
  );
  assert.equal(oldDb.type, "pending", JSON.stringify(oldDb));
  assert.equal("models" in oldDb.ops[0], false, "旧库不支持模型上限时不带 models 键，避免误清空");

  const missingId = await buildChatFormOutcome("plan_team_upsert", { name: "缺编号" }, {}, deps);
  assert.equal(missingId.type, "notice");
  assert.match(missingId.text, /团队编号/);

  for (const [name, op] of [
    ["plan_team_disable", "team.disable"],
    ["plan_team_enable", "team.enable"],
    ["plan_team_delete", "team.delete"],
  ]) {
    const outcome = await buildChatFormOutcome(name, { id: "tm-chat-1" }, {}, deps);
    assert.equal(outcome.type, "pending", `${name}: ${JSON.stringify(outcome)}`);
    assert.deepEqual(outcome.ops, [{ op, id: "tm-chat-1" }], name);
  }
});

test("AC-4/AC-5 共享确认卡与二次验证接线：引用错误清单展示、未通过禁用确认、删除标记与成功回目录", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /report\.errors\.map/, "计划拒绝文案（含删除引用清单）在共享确认卡完整显示");
  assert.match(dialog, /!report\?\.ok/, "计划未通过时确认门禁关闭，不提交应用");
  assert.match(dialog, /reauth=\{Boolean\(report\?\.ok && reauthRequired\)\}/, "敏感操作确认卡按计划要求二次验证");
  assert.match(dialog, /reauthForChange\(/, "确认卡提交前走二次验证换取一次性凭证");
  assert.match(dialog, /extraDisabled=\{!report\?\.ok/, "未通过计划禁用确认按钮");
  assert.match(dialog, /!token/, "无令牌不可确认（预览被拒时不签发令牌）");

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(teamDetail, /deleting:\s*true/, "团队删除待办标记 deleting 走二次验证与删除后跳转");
  assert.match(teamDetail, /onApplied=\{pending\?\.deleting \?/, "删除成功后走回目录逻辑");
  assert.match(teamDetail, /navigate\("\/teams"\)/, "删除成功后返回团队列表");
});

test("AC-5 角色入口与对话入口：团队生命周期按钮用 canManageTeam、组织角色无 ChatUI", () => {
  assert.equal(typeof permissionsModule.canManageTeam, "function");
  const canManageTeam = permissionsModule.canManageTeam;
  const cases = [
    [{ role: "platform_admin", actions: ["team.write"], scope: null }, true],
    // #482 已确认口径：组织管理员按 adminOrgIds 逐组织判定，缺 adminOrgIds 按空集合失败关闭。
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: ["org-a"] }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org" }, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org" }, false],
    [{ role: "internal_member", actions: ["team.write"], scope: "org" }, false],
    [{ role: "ops", actions: ["team.write"], scope: null }, false],
    [{ role: "cost_admin", actions: ["team.write"], scope: null }, false],
    [{ role: "internal_readonly", actions: ["team.write"], scope: null }, false],
    [{ role: "platform_admin", actions: [], scope: null }, false],
    [{ role: "org_admin", actions: [], scope: "org" }, false],
    [{ role: null, actions: ["team.write"], scope: null }, false],
  ];
  for (const [permissions, expected] of cases) {
    assert.equal(canManageTeam(permissions), expected, `canManageTeam ${JSON.stringify(permissions)}`);
  }

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(
    teamDetail,
    /import\s*\{[^}]*canManageTeam[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "团队详情引入共用的团队本身写入口判定"
  );
  assert.match(teamDetail, /const\s+\w+\s*=\s*canManageTeam\(permissions,\s*team\.organization_id\)/, "团队详情用 canManageTeam 按团队所属组织判定团队本身入口");
  assert.equal(
    /const\s+\w+\s*=\s*can\("team\.write"\)/.test(teamDetail),
    false,
    "团队本身的编辑/停用/启用/删除不得直接按 team.write 显示（团队管理员也会持有该动作）"
  );
  const gate = /const\s+(\w+)\s*=\s*canManageTeam\(permissions,\s*team\.organization_id\)/.exec(teamDetail);
  assert.ok(gate, "团队详情应有 canManageTeam 门控变量");
  const gateName = gate[1];
  assert.match(
    teamDetail,
    new RegExp(`${gateName} \\?[\\s\\S]{0,560}?编辑团队[\\s\\S]{0,360}?停用[\\s\\S]{0,360}?启用[\\s\\S]{0,320}?删除`),
    "编辑/停用/启用/删除团队入口受 canManageTeam 控制"
  );

  const appShell = readSource("components/app/AppShell.tsx");
  assert.match(
    appShell,
    /chatAllowed\s*=\s*permissions\.actions\.includes\("chat\.use"\)/,
    "对话入口按 chat.use 动作判定（组织管理员/组织成员无 ChatUI 入口）"
  );
});
