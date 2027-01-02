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

// 议题 #141：维护团队成员与成员密钥级联（前端入口判权、表单规则与接线守卫）。
// 测试方案：docs/test/141-维护团队成员与成员密钥级联.md
const permissionsModule = await import("../../src/lib/permissions.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const identity = await import("../../src/lib/identity.ts");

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

const MEMBERS = [
  { user_id: "acct-teama", role: "admin", enabled: true },
  { user_id: "acct-member", role: "user", enabled: true },
  { user_id: "acct-off", role: "admin", enabled: false },
];

test("AC-1/AC-4 团队成员写入口判定集中在 permissions.ts：team.write 且平台超管、绑定组织管理员或本团队启用中的启用团队管理员", () => {
  assert.equal(
    typeof permissionsModule.canManageTeamMembers,
    "function",
    "src/lib/permissions.ts 应导出共用的团队成员写入口判定 canManageTeamMembers(permissions, { teamEnabled, members })"
  );
  assert.equal(
    typeof permissionsModule.canManageTeam,
    "function",
    "src/lib/permissions.ts 应导出共用的团队本身写入口判定 canManageTeam(permissions)"
  );
  const canManage = permissionsModule.canManageTeamMembers;
  // #482 Q1/Q5：组织管理员按 adminOrgIds 判定（非管理员绑定组织走启用中团队管理员分支）；
  // internal_member 团队管理员与后端 is_team_admin 同口径补齐。
  const team = { teamEnabled: true, members: MEMBERS, teamOrgId: "org-a" };
  const cases = [
    [{ role: "platform_admin", actions: ["team.write"], scope: null, accountId: "acct-root" }, team, true],
    [
      { role: "org_admin", actions: ["team.write"], scope: "org", accountId: "acct-orgadmin", adminOrgIds: ["org-a"] },
      team,
      true,
    ],
    [
      { role: "org_admin", actions: ["team.write"], scope: "org", accountId: "acct-orgadmin" },
      team,
      false,
    ],
    [
      { role: "org_admin", actions: ["team.write"], scope: "org", accountId: "acct-orgadmin", adminOrgIds: ["org-a"] },
      { teamEnabled: true, members: MEMBERS, teamOrgId: "org-b" },
      false,
    ],
    [
      { role: "org_admin", actions: ["team.write"], scope: "org", accountId: "acct-teama", adminOrgIds: ["org-a"] },
      { teamEnabled: true, members: MEMBERS, teamOrgId: "org-b" },
      true,
    ],
    [{ role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-teama" }, team, true],
    [{ role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-member" }, team, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-off" }, team, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-ghost" }, team, false],
    [
      { role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-teama" },
      { teamEnabled: false, members: MEMBERS },
      false,
    ],
    [
      { role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-teama" },
      { teamEnabled: true, members: [] },
      false,
    ],
    [{ role: "internal_readonly", actions: ["team.write"], scope: null, accountId: "acct-ro" }, team, false],
    [{ role: "ops", actions: ["team.write"], scope: null, accountId: "acct-ops" }, team, false],
    [{ role: "cost_admin", actions: ["team.write"], scope: null, accountId: "acct-cost" }, team, false],
    [{ role: "internal_member", actions: ["team.write"], scope: "org", accountId: "acct-teama" }, team, true],
    [{ role: "internal_member", actions: ["team.write"], scope: "org", accountId: "acct-other" }, team, false],
    [
      { role: "internal_member", actions: ["team.write"], scope: "org", accountId: "acct-teama" },
      { teamEnabled: false, members: MEMBERS, teamOrgId: "org-a" },
      false,
    ],
    // #482 D-1：internal_member 真实会话 actions 不含 team.write（server/auth/permissions.py MATRIX_ZH），
    // 团队管理员由后端 change_flow.py _check_ops_permission 特判 + check_team_member/is_team_admin 放行。
    [
      { role: "internal_member", actions: ["team.read", "team.invite"], scope: "org", accountId: "acct-teama" },
      team,
      true,
    ],
    [
      { role: "internal_member", actions: ["team.read", "team.invite"], scope: "org", accountId: "acct-member" },
      team,
      false,
    ],
    [
      { role: "internal_member", actions: ["team.read", "team.invite"], scope: "org", accountId: "acct-off" },
      team,
      false,
    ],
    [
      { role: "internal_member", actions: ["team.read", "team.invite"], scope: "org", accountId: "acct-teama" },
      { teamEnabled: false, members: MEMBERS, teamOrgId: "org-a" },
      false,
    ],
    // 特判仅限 internal_member：org_member / org_admin 缺 team.write 仍拒绝团队成员维护。
    [
      { role: "org_member", actions: ["team.read", "team.invite"], scope: "org", accountId: "acct-teama" },
      team,
      false,
    ],
    [
      { role: "org_admin", actions: ["team.read", "team.invite"], scope: "org", accountId: "acct-orgadmin", adminOrgIds: ["org-a"] },
      team,
      false,
    ],
    [{ role: "machine", actions: ["team.write"], scope: null, accountId: "acct-teama" }, team, false],
    [{ role: "platform_admin", actions: [], scope: null, accountId: "acct-root" }, team, false],
    [{ role: "org_admin", actions: [], scope: "org", accountId: "acct-orgadmin", adminOrgIds: ["org-a"] }, team, false],
    [{ role: null, actions: ["team.write"], scope: null, accountId: "acct-teama" }, team, false],
  ];
  for (const [permissions, context, expected] of cases) {
    assert.equal(
      canManage(permissions, context),
      expected,
      `canManageTeamMembers ${JSON.stringify(permissions)} ${JSON.stringify(context)}`
    );
  }

  const canTeam = permissionsModule.canManageTeam;
  const teamCases = [
    [{ role: "platform_admin", actions: ["team.write"], scope: null }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: ["org-a"] }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: [] }, false],
    [{ role: "org_admin", actions: ["team.write"], scope: "org" }, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org" }, false],
    [{ role: "ops", actions: ["team.write"], scope: null }, false],
    [{ role: "internal_readonly", actions: ["team.write"], scope: null }, false],
    [{ role: "platform_admin", actions: [], scope: null }, false],
    [{ role: "org_admin", actions: [], scope: "org", adminOrgIds: ["org-a"] }, false],
    [{ role: null, actions: ["team.write"], scope: null }, false],
  ];
  for (const [permissions, expected] of teamCases) {
    assert.equal(canTeam(permissions), expected, `canManageTeam ${JSON.stringify(permissions)}`);
  }

  // 权限上下文补当前账号编号（仅前端内部传递，不改接口响应）。
  const permissionsSource = readSource("lib/permissions.ts");
  assert.match(permissionsSource, /accountId/, "permissions.ts 权限上下文需携带当前账号编号 accountId");
  const appShell = readSource("components/app/AppShell.tsx");
  assert.match(
    appShell,
    /accountId=\{session\.account\?\.id/,
    "AppShell 把 session.account.id 传给 PermissionsProvider（不改接口响应）"
  );
});

test("AC-4 页面写入口按角色显隐：团队详情成员入口用 canManageTeamMembers、团队本身入口用 canManageTeam，用户详情团队入口仅超管或组织管理员", () => {
  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(
    teamDetail,
    /import\s*\{[^}]*canManageTeamMembers[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "团队详情从 permissions.ts 引入共用团队成员判定"
  );
  assert.match(
    teamDetail,
    /import\s*\{[^}]*canManageTeam[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "团队详情从 permissions.ts 引入团队本身判定"
  );
  assert.match(teamDetail, /usePermissions\(\)/, "团队详情从权限上下文取当前账号与权限");
  const memberGate = /const\s+(\w+)\s*=\s*canManageTeamMembers\(/.exec(teamDetail);
  assert.ok(memberGate, "团队详情应有 `const <写权限变量> = canManageTeamMembers(...)`");
  const memberGateCall = teamDetail.slice(memberGate.index, memberGate.index + 260);
  assert.match(memberGateCall, /team\.enabled/, "canManageTeamMembers 传入团队启用状态 team.enabled");
  assert.match(memberGateCall, /data\.members/, "canManageTeamMembers 传入当前成员列表 data.members");
  assert.match(memberGateCall, /team\.organization_id|teamOrgId/, "canManageTeamMembers 传入团队所属组织（#482）");
  const memberGateName = memberGate[1];
  assert.match(
    teamDetail,
    new RegExp(`${memberGateName} \\? \\<Button[\\s\\S]{0,520}?添加成员`),
    "添加成员入口受 canManageTeamMembers 结果控制"
  );
  assert.match(
    teamDetail,
    new RegExp(`${memberGateName} \\? \\(\\s*<>[\\s\\S]{0,520}?改角色[\\s\\S]{0,320}?移除`),
    "改角色与移除入口受 canManageTeamMembers 结果控制"
  );
  const teamGate = /const\s+(\w+)\s*=\s*canManageTeam\(([^;\n]*)\)/.exec(teamDetail);
  assert.ok(teamGate, "团队详情应有 `const <团队写变量> = canManageTeam(permissions, team.organization_id)`");
  assert.match(teamGate[2], /permissions/, "canManageTeam 传入权限上下文");
  assert.match(teamGate[2], /organization_id|orgId/, "canManageTeam 传入团队所属组织（#482 逐组织判定）");
  const teamGateName = teamGate[1];
  assert.match(
    teamDetail,
    new RegExp(`${teamGateName} \\?[\\s\\S]{0,520}?编辑团队[\\s\\S]{0,360}?停用[\\s\\S]{0,320}?删除`),
    "编辑/停用/启用/删除团队按钮只对平台超管或绑定组织管理员显示"
  );
  assert.equal(
    /canWriteTeam\s*\?[^]*?添加成员/.test(teamDetail.slice(0, teamDetail.indexOf("添加成员"))),
    false,
    "成员入口不得再直接由 team.write 决定"
  );

  const userDetail = readSource("pages/UserDetail.tsx");
  assert.match(
    userDetail,
    /import\s*\{[^}]*canManageTeam[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "用户详情从 permissions.ts 引入团队写入口判定"
  );
  assert.match(userDetail, /usePermissions\(\)/, "用户详情从权限上下文取当前账号与权限");
  const userTeamGate = /const\s+(\w+)\s*=\s*canManageTeam\(/.exec(userDetail);
  assert.ok(userTeamGate, "用户详情团队写入口应使用 canManageTeam(permissions)（团队管理员从团队详情维护）");
  const userTeamGateName = userTeamGate[1];
  assert.equal(
    new RegExp(`const\\s+${userTeamGateName}\\s*=\\s*can\\("team\\.write"\\)`).test(userDetail),
    false,
    "用户详情团队写入口不得再直接用 team.write"
  );
  assert.match(
    userDetail,
    new RegExp(`${userTeamGateName} \\? \\(\\s*<Button[\\s\\S]{0,260}?加入团队`),
    "加入团队入口只在平台超管或绑定组织管理员可见"
  );
  const teamsBlock = userDetail.slice(userDetail.indexOf("data.teams.map"));
  assert.match(
    teamsBlock,
    new RegExp(`${userTeamGateName} \\? \\(\\s*<>[\\s\\S]{0,560}?改角色[\\s\\S]{0,320}?移除`),
    "用户详情团队行改角色与移除只对平台超管或绑定组织管理员显示"
  );
});

test("AC-1 团队成员表单团队模式支持可选直接填用户编号，下拉仍只列启用用户且提交不提前拦截", () => {
  const sheet = readSource("components/app/MembershipFormSheet.tsx");
  assert.ok(sheet.includes("member-form-user-manual"), "团队成员表单保留可选用户编号输入");
  assert.ok(sheet.includes("或直接填用户编号"), "团队成员表单有「或直接填用户编号（可选）」字段");
  assert.equal(
    /mode === "org" && !editingMode/.test(sheet),
    false,
    "直接填用户编号输入不再只限组织模式，团队模式也提供"
  );
  assert.match(
    sheet,
    /!editingMode \? \(\s*<FormField id="member-form-user-manual"/,
    "团队模式（以及组织模式）非编辑时都渲染直接填用户编号输入"
  );
  assert.match(sheet, /filter\(\(u\) => u\.enabled\)/, "用户下拉仍只列启用中的用户");
  const submitStart = sheet.indexOf("const submit");
  const submitEnd = sheet.indexOf("return (", submitStart);
  const submitBlock = sheet.slice(submitStart, submitEnd);
  assert.match(submitBlock, /effectiveUserId = \(manualUserId\.trim\(\) \|\| userId\)\.trim\(\)/, "提交时直接填写的编号优先");
  assert.match(submitBlock, /op: "team\.member\.upsert"/, "团队成员提交 team.member.upsert 计划");
  assert.equal(/users\.(find|some)/.test(submitBlock), false, "提交前不按用户列表提前拦截存在性或停用");
  assert.equal(/停用|disabled/.test(submitBlock), false, "提交前不提前拦截停用用户，统一由预览拒绝");
});

test("AC-1/AC-2 团队成员表单与确认卡提示：重复添加按修改、停用用户仅新加入拒绝且存量放行、至少保留一个启用中的团队管理员", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /report\.errors\.map/, "计划拒绝文案（含最后团队管理员 409 原因）在共享确认卡显示");
  assert.match(dialog, /!report\?\.ok/, "计划未通过时确认门禁关闭，不提交应用");
  assert.match(dialog, /!preview\.confirm\.confirmable/, "三项未齐或不可确认时不签发/应用");
  const sheet = readSource("components/app/MembershipFormSheet.tsx");
  assert.match(sheet, /重复添加/, "团队成员表单提示重复添加按修改处理");
  assert.match(sheet, /(按修改|不新增)/, "团队成员表单说明重复添加不新增成员行");
  assert.match(sheet, /新加入/, "团队成员表单说明停用用户仅新加入被拒");
  assert.match(sheet, /(已有|存量)/, "团队成员表单说明已有成员关系仍可改角色/启停/移除");
  assert.match(sheet, /至少保留一个启用中的团队管理员/, "团队成员表单提示最后启用团队管理员保护");
});

test("AC-3 团队成员密钥级联提示：停用或移除只停本团队非服务账号密钥、立即失效、重新加入或启用不恢复", () => {
  const sheet = readSource("components/app/MembershipFormSheet.tsx");
  assert.match(sheet, /服务账号/, "团队成员表单说明只停本团队非服务账号密钥");
  assert.match(sheet, /密钥/, "团队成员表单说明密钥级联");
  assert.match(sheet, /(不恢复|不会恢复|不会自动恢复)/, "团队成员表单说明重新加入/启用不恢复旧密钥");
  assert.match(sheet, /(不需要重载|立即生效|立即失效)/, "团队成员表单说明改动免重载即时生效");
});

test("AC-1 对话团队成员表单与页面同一组操作，不提前拦截并由预览统一拒绝", async () => {
  assert.equal(typeof buildChatFormOutcome, "function");
  const upsert = await buildChatFormOutcome(
    "plan_team_member_upsert",
    { team_id: "tm-a", user_id: "u-disabled", role: "admin", enabled: "true" },
    {},
    deps
  );
  assert.equal(upsert.type, "pending", JSON.stringify(upsert));
  assert.deepEqual(upsert.ops, [
    {
      op: "team.member.upsert",
      team_id: "tm-a",
      user_id: "u-disabled",
      role: "admin",
      enabled: true,
    },
  ]);
  const disable = await buildChatFormOutcome(
    "plan_team_member_upsert",
    { team_id: "tm-a", user_id: "u-member-a", role: "user", enabled: "false" },
    {},
    deps
  );
  assert.equal(disable.type, "pending", JSON.stringify(disable));
  assert.deepEqual(disable.ops, [
    {
      op: "team.member.upsert",
      team_id: "tm-a",
      user_id: "u-member-a",
      role: "user",
      enabled: false,
    },
  ]);
  const remove = await buildChatFormOutcome(
    "plan_team_member_remove",
    { team_id: "tm-a", user_id: "u-member-a", role: "admin" },
    {},
    deps
  );
  assert.equal(remove.type, "pending", JSON.stringify(remove));
  assert.deepEqual(remove.ops, [{ op: "team.member.remove", team_id: "tm-a", user_id: "u-member-a" }]);
  const missing = await buildChatFormOutcome("plan_team_member_upsert", { team_id: "tm-a" }, {}, deps);
  assert.equal(missing.type, "notice", JSON.stringify(missing));
  assert.match(missing.text, /团队编号和用户编号/);
});

test("AC-4 无 ChatUI 入口：仅持有 chat.use 动作的角色显示对话区与入口", () => {
  const appShell = readSource("components/app/AppShell.tsx");
  assert.match(appShell, /const chatAllowed = permissions\.actions\.includes\("chat\.use"\)/, "对话入口按 chat.use 动作判定");
  assert.match(appShell, /\{chatAllowed \? \(/, "ChatUI 面板只在 chat.use 时渲染");
  assert.match(appShell, /showAgentToggle=\{chatAllowed\}/, "顶栏对话入口开关受 chatAllowed 控制");
});

test("AC-4 审计范围展示：团队成员变更以 change 来源进入时间线文本，变更记录不对权限类成员变更误报影响范围", () => {
  assert.equal(
    identity.timelineEventText({
      source: "change",
      ops: ["team.member.upsert", "team.member.remove"],
      reason: "维护团队成员",
    }),
    "team.member.upsert、team.member.remove：维护团队成员"
  );
  assert.equal(identity.timelineSourceText("change"), "变更");
  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(teamDetail, /<IdentityTimeline events=\{data\.timeline\} \/>/, "团队详情时间线展示接口返回的成员变更事件");
  const changes = readSource("pages/Changes.tsx");
  assert.match(
    changes,
    /row\.category === "reload" \|\| row\.category === "permission"[\s\S]{0,120}?return null/,
    "变更记录不对权限类（含团队成员）变更误报「影响范围未知」或「近 N 天没有调用」"
  );
  assert.match(changes, /row\.scope\.join/, "变更记录读取接口返回的 scope 展示审计范围");
});
