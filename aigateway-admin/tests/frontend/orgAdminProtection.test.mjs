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

// 议题 #139：管理组织成员关系并保护最后一名组织管理员（前端入口判权与接线守卫）。
const permissionsModule = await import("../../src/lib/permissions.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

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

test("AC-4 组织成员写入口判定集中在 permissions.ts：team.write 且平台超管或组织管理员", () => {
  assert.equal(
    typeof permissionsModule.canManageOrgMembers,
    "function",
    "src/lib/permissions.ts 应导出共用的组织成员写入口判定 canManageOrgMembers(permissions)"
  );
  const canManage = permissionsModule.canManageOrgMembers;
  // #482 Q1：组织管理员按 adminOrgIds 判定（多组织混合角色逐组织收紧，读取失败空集合失败关闭）。
  const cases = [
    [{ role: "platform_admin", actions: ["team.write"], scope: null }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: ["org-a"] }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: [] }, false],
    [{ role: "org_admin", actions: ["team.write"], scope: "org" }, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org", adminOrgIds: ["org-a"] }, false],
    [{ role: "internal_readonly", actions: ["team.write"], scope: null }, false],
    [{ role: "ops", actions: ["team.write"], scope: null }, false],
    [{ role: "cost_admin", actions: ["team.write"], scope: null }, false],
    [{ role: "internal_member", actions: ["team.write"], scope: "org" }, false],
    [{ role: "machine", actions: ["team.write"], scope: null }, false],
    [{ role: "platform_admin", actions: [], scope: null }, false],
    [{ role: "org_admin", actions: [], scope: "org", adminOrgIds: ["org-a"] }, false],
    [{ role: null, actions: ["team.write"], scope: null }, false],
  ];
  for (const [permissions, expected] of cases) {
    assert.equal(canManage(permissions), expected, JSON.stringify(permissions));
  }

  const orgDetail = readSource("pages/OrganizationDetail.tsx");
  assert.match(
    orgDetail,
    /import\s*\{[^}]*canManageOrgMembers[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "组织详情从 permissions.ts 引入共用判定"
  );
  assert.match(
    orgDetail,
    /const canWriteMember\s*=\s*canManageOrgMembers\(permissions,\s*id\)/,
    "组织详情的组织成员写入口按当前组织 id 判定（#482）"
  );
  assert.equal(
    /const canWriteMember\s*=\s*can\("team\.write"\)/.test(orgDetail),
    false,
    "组织详情不得再直接用 team.write 决定组织成员写入口"
  );
  assert.match(orgDetail, /canWriteMember \?[\s\S]{0,400}?添加成员/, "添加成员入口受统一判定控制");
  assert.match(
    orgDetail,
    /canWriteMember \? \(\s*<>[\s\S]{0,400}?改角色[\s\S]{0,220}?移除/,
    "组织详情的改角色与移除入口受统一判定控制"
  );

  const userDetail = readSource("pages/UserDetail.tsx");
  assert.match(
    userDetail,
    /import\s*\{[^}]*canManageOrgMembers[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "用户详情从 permissions.ts 引入共用判定"
  );
  assert.match(
    userDetail,
    /const canWriteOrgMember\s*=\s*canManageOrgMembers\(/,
    "用户详情的组织成员写入口改用统一判定"
  );
  assert.equal(
    /const canWriteOrgMember\s*=\s*can\("team\.write"\)/.test(userDetail),
    false,
    "用户详情不得再直接用 team.write 决定组织成员写入口"
  );
  // #141 已审设计 §5（后续设计，优先于 #139 旧口径）：用户详情页团队成员写入口
  // （加入团队、团队行改角色/移除）只对平台超管或绑定组织管理员显示；团队管理员从
  // 本管理团队的团队详情维护，不再用 team.write 直接门控用户详情入口。
  assert.match(
    userDetail,
    /import\s*\{[^}]*canManageTeam[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "用户详情从 permissions.ts 引入团队写入口判定 canManageTeam"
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
  assert.match(userDetail, /canWriteOrgMember \? <Button[\s\S]{0,160}?加入组织/, "加入组织入口受统一判定控制");
  assert.match(
    userDetail,
    new RegExp(`${userTeamGateName} \\? \\(\\s*<Button[\\s\\S]{0,260}?加入团队`),
    "加入团队入口只在平台超管或绑定组织管理员可见"
  );
  assert.match(
    userDetail,
    /canManageOrgMembers\(permissions,\s*org\.organization_id\) \? \(\s*<>[\s\S]{0,400}?改角色[\s\S]{0,220}?移除/,
    "用户详情的组织行按行组织判定，改角色与移除入口受统一判定控制"
  );
  const teamsBlock = userDetail.slice(userDetail.indexOf("data.teams.map"));
  assert.match(
    teamsBlock,
    new RegExp(`${userTeamGateName} \\? \\(\\s*<>[\\s\\S]{0,560}?改角色[\\s\\S]{0,320}?移除`),
    "用户详情团队行改角色与移除只对平台超管或绑定组织管理员显示"
  );
});

test("AC-1 组织详情与用户详情成员写入口统一走共享预览确认，拒绝文案同一确认卡显示", () => {
  const orgDetail = readSource("pages/OrganizationDetail.tsx");
  const userDetail = readSource("pages/UserDetail.tsx");
  for (const [name, source] of [
    ["OrganizationDetail.tsx", orgDetail],
    ["UserDetail.tsx", userDetail],
  ]) {
    assert.ok(source.includes("MembershipFormSheet"), `${name} 使用组织成员写表单`);
    assert.ok(source.includes("PlanApplyDialog"), `${name} 使用共享预览确认框`);
    assert.match(source, /op: "org\.member\.remove"/, `${name} 移除成员走 org.member.remove 计划`);
  }
  const sheet = readSource("components/app/MembershipFormSheet.tsx");
  assert.match(sheet, /op: "org\.member\.upsert"/, "成员表单提交 org.member.upsert 计划");
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /report\.errors\.map/, "计划拒绝文案在共享确认卡显示同一文案");
  assert.match(dialog, /!report\?\.ok/, "计划未通过时确认门禁关闭、不提交应用");
});

test("AC-3 用户详情顶栏停用/启用统一走 user.disable/user.enable，不按登录账号分叉", () => {
  const userDetail = readSource("pages/UserDetail.tsx");
  const start = userDetail.indexOf("const toggleUser");
  const end = userDetail.indexOf("const removeOrg", start);
  assert.ok(start >= 0 && end > start, "找不到用户详情顶栏 toggleUser 实现");
  const toggleBlock = userDetail.slice(start, end);
  assert.equal(
    /disableAccount\(|enableAccount\(/.test(toggleBlock),
    false,
    "顶栏停用/启用不得再按 authAccount 分叉调用账号停用/启用接口"
  );
  assert.equal(/authAccount/.test(toggleBlock), false, "顶栏不再按 authAccount 分叉");
  assert.match(toggleBlock, /op: "user\.disable"/, "顶栏停用走 user.disable 预览确认");
  assert.match(toggleBlock, /op: "user\.enable"/, "顶栏启用走 user.enable 预览确认");

  const accountsImport = userDetail.match(/import\s*\{([^}]*)\}\s*from\s*"@\/lib\/accounts"/);
  if (accountsImport) {
    assert.equal(
      /disableAccount|enableAccount/.test(accountsImport[1]),
      false,
      "UserDetail 不再使用账号停用/启用接口"
    );
  }
  const authCard = readSource("components/app/UserAuthCard.tsx");
  assert.match(authCard, /disableAccount\(/, "登录账号卡片停用仍走登录账号管理接口");
  assert.match(authCard, /enableAccount\(/, "登录账号卡片启用仍走登录账号管理接口");
});

test("AC-2 对话线组织成员表单与页面同操作，权限矩阵不收口", async () => {
  const upsert = await buildChatFormOutcome(
    "plan_org_member_upsert",
    {
      user_id: "u-member-a",
      organization_id: "org-a",
      user_role: "org_admin",
      enabled: "true",
    },
    {},
    deps
  );
  assert.equal(upsert.type, "pending", JSON.stringify(upsert));
  assert.deepEqual(upsert.ops, [
    {
      op: "org.member.upsert",
      user_id: "u-member-a",
      organization_id: "org-a",
      user_role: "org_admin",
      enabled: true,
    },
  ]);
  const remove = await buildChatFormOutcome(
    "plan_org_member_remove",
    { user_id: "u-member-a", organization_id: "org-a", user_role: "org_member" },
    {},
    deps
  );
  assert.equal(remove.type, "pending", JSON.stringify(remove));
  assert.deepEqual(remove.ops, [
    { op: "org.member.remove", user_id: "u-member-a", organization_id: "org-a" },
  ]);
  // 缺少编号时不出计划、给明确提示。
  const missing = await buildChatFormOutcome(
    "plan_org_member_upsert",
    { user_id: "u-member-a" },
    {},
    deps
  );
  assert.equal(missing.type, "notice", JSON.stringify(missing));
  assert.match(missing.text, /用户编号和组织编号/);
});
