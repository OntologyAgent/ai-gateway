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

// 议题 #482：组织管理员委托与绑定范围权限（前端能力推导与入口显隐）。
// 测试方案：docs/test/482-组织管理员委托与绑定范围权限.md
// React 组件不在本进程渲染：能力判定用纯函数断言，页面接线用源码断言；页面交互与截图由人工验收覆盖。
const permissionsModule = await import("../../src/lib/permissions.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function responseLike(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  };
}

const ALL_ACTIONS = [
  "team.write",
  "project.write",
  "key.write",
  "org.invite",
  "team.invite",
  "quota.write",
  "identity.write",
  "chat.use",
];

const T = (role, extra = {}) => ({
  role,
  actions: ALL_ACTIONS,
  scope: role === "platform_admin" ? null : "org",
  accountId: "acct-self-482",
  ...extra,
});

const SELF_MIXED = {
  organizations: [
    { organization_id: "org-a", user_role: "org_admin", enabled: true },
    { organization_id: "org-b", user_role: "org_member", enabled: true },
    { organization_id: "org-off", user_role: "org_admin", enabled: false },
  ],
  teams: [
    { team_id: "tm-a", role: "admin", enabled: true },
    { team_id: "tm-a2", role: "admin", enabled: true },
    { team_id: "tm-b", role: "user", enabled: true },
    { team_id: "tm-b2", role: "admin", enabled: true },
    { team_id: "tm-off", role: "admin", enabled: false },
  ],
};

const TEAMS_PAYLOAD = {
  teams: [
    { id: "tm-a", enabled: true },
    { id: "tm-a2", enabled: false },
    { id: "tm-b", enabled: true },
    { id: "tm-b2", enabled: true },
    { id: "tm-off", enabled: true },
  ],
};

const TEAM_MEMBERS = [
  { user_id: "acct-self-482", role: "admin", enabled: true },
  { user_id: "acct-other", role: "user", enabled: true },
  { user_id: "acct-off-admin", role: "admin", enabled: false },
];

const withFetch = async (handler, fn) => {
  const original = globalThis.fetch;
  globalThis.fetch = handler;
  try {
    return await fn();
  } finally {
    globalThis.fetch = original;
  }
};

test("AC-1 能力推导：从 self 与 teams 推导 adminOrgIds/managedTeamIds，读取失败按空集合失败关闭", async () => {
  assert.equal(typeof permissionsModule.deriveWriteScope, "function", "permissions.ts 应导出 deriveWriteScope");
  assert.equal(typeof permissionsModule.loadWriteScope, "function", "permissions.ts 应导出 loadWriteScope");
  const derive = permissionsModule.deriveWriteScope;

  const platformDerived = derive(T("platform_admin"), SELF_MIXED, TEAMS_PAYLOAD);
  assert.ok(
    Array.isArray(platformDerived.adminOrgIds) && Array.isArray(platformDerived.managedTeamIds),
    "平台超管推导结果仍是空集合形状（能力判定按角色直接放行）"
  );
  assert.deepEqual(
    derive(T("org_admin"), SELF_MIXED, TEAMS_PAYLOAD),
    { adminOrgIds: ["org-a"], managedTeamIds: ["tm-a", "tm-b2"] },
    "组织管理员只取启用且 org_admin 的绑定组织；团队管理员取启用团队且启用成员关系的 admin 团队"
  );
  assert.deepEqual(
    derive(T("org_member"), SELF_MIXED, TEAMS_PAYLOAD),
    { adminOrgIds: [], managedTeamIds: ["tm-a", "tm-b2"] },
    "组织成员即使有 org_admin 成员行也不是管理员"
  );
  assert.deepEqual(
    derive(T("internal_member"), SELF_MIXED, TEAMS_PAYLOAD),
    { adminOrgIds: [], managedTeamIds: ["tm-a", "tm-b2"] },
    "internal_member 保持最小权限，不因 org_admin 成员行提升"
  );
  assert.deepEqual(derive(T("org_admin"), null, TEAMS_PAYLOAD), { adminOrgIds: [], managedTeamIds: [] }, "self 为空失败关闭");
  assert.deepEqual(derive(T("org_admin"), SELF_MIXED, null), { adminOrgIds: [], managedTeamIds: [] }, "teams 为空失败关闭");
  assert.deepEqual(
    derive(T("org_admin"), { organizations: [], teams: [] }, { teams: [] }),
    { adminOrgIds: [], managedTeamIds: [] },
    "空数组推导为空集合"
  );

  // loadWriteScope：读取既有 GET /api/users/{self} 与 GET /api/teams，任一失败按空集合失败关闭。
  const calls = [];
  const okFetch = async (url) => {
    calls.push(String(url));
    if (String(url).includes("/api/users/")) {
      return responseLike(200, { user: { id: "acct-self-482" }, organizations: SELF_MIXED.organizations, teams: SELF_MIXED.teams, keys: [], timeline: [] });
    }
    if (String(url).includes("/api/teams")) return responseLike(200, TEAMS_PAYLOAD);
    return responseLike(404, {});
  };
  await withFetch(okFetch, async () => {
    const scope = await permissionsModule.loadWriteScope(T("org_admin"));
    assert.deepEqual(scope, { adminOrgIds: ["org-a"], managedTeamIds: ["tm-a", "tm-b2"] });
  });
  assert.ok(calls.some((url) => url.includes("/api/users/acct-self-482")), "读取当前账号详情 GET /api/users/{self}");
  assert.ok(calls.some((url) => url.includes("/api/teams")), "读取团队列表 GET /api/teams（取 enabled）");

  for (const failing of ["users", "teams", "throw"]) {
    await withFetch(
      async (url) => {
        if (failing === "throw") throw new Error("network down");
        if (failing === "users" && String(url).includes("/api/users/")) return responseLike(503, { error: "keys_unreadable" });
        if (failing === "teams" && String(url).includes("/api/teams")) return responseLike(503, { error: "keys_unreadable" });
        if (String(url).includes("/api/users/")) {
          return responseLike(200, { organizations: SELF_MIXED.organizations, teams: SELF_MIXED.teams, keys: [], timeline: [] });
        }
        return responseLike(200, TEAMS_PAYLOAD);
      },
      async () => {
        const scope = await permissionsModule.loadWriteScope(T("org_admin"));
        assert.deepEqual(scope, { adminOrgIds: [], managedTeamIds: [] }, `读取失败（${failing}）按空集合失败关闭`);
      }
    );
  }

  // 页面接线：AppShell 用 loadWriteScope 把推导结果放进权限上下文（不改接口响应字段）。
  const appShell = readSource("components/app/AppShell.tsx");
  assert.match(appShell, /loadWriteScope/, "AppShell 调用 loadWriteScope 推导写范围");
  assert.match(appShell, /adminOrgIds/, "权限上下文携带 adminOrgIds");
  assert.match(appShell, /managedTeamIds/, "权限上下文携带 managedTeamIds");
  const permissionsSource = readSource("lib/permissions.ts");
  assert.match(permissionsSource, /adminOrgIds/, "permissions.ts 使用 adminOrgIds");
  assert.match(permissionsSource, /managedTeamIds/, "permissions.ts 使用 managedTeamIds");
});

test("AC-2 AC-4 组织成员与组织邀请判定：仅平台超管或 adminOrgIds 内组织，组织详情/用户详情按行判定", () => {
  const { canManageOrgMembers, canManageOrgInvites } = permissionsModule;
  assert.equal(typeof canManageOrgMembers, "function");
  assert.equal(typeof canManageOrgInvites, "function");

  // 平台超管：不依赖推导集合，按动作放行任意组织
  assert.equal(canManageOrgMembers(T("platform_admin"), "org-x"), true);
  assert.equal(canManageOrgMembers(T("platform_admin")), true);
  assert.equal(canManageOrgInvites(T("platform_admin"), "org-x"), true);
  // 组织管理员：仅 adminOrgIds 内组织
  const adminA = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  assert.equal(canManageOrgMembers(adminA, "org-a"), true);
  assert.equal(canManageOrgMembers(adminA, "org-b"), false);
  assert.equal(canManageOrgMembers(adminA), true, "顶层「加入组织」入口在存在管理组织时可用");
  assert.equal(canManageOrgInvites(adminA, "org-a"), true);
  assert.equal(canManageOrgInvites(adminA, "org-b"), false);
  // 读取失败导致 adminOrgIds 为空：入口隐藏、不放开
  const adminEmpty = T("org_admin", { adminOrgIds: [], managedTeamIds: [] });
  assert.equal(canManageOrgMembers(adminEmpty, "org-a"), false);
  assert.equal(canManageOrgMembers(adminEmpty), false);
  assert.equal(canManageOrgInvites(adminEmpty, "org-a"), false);
  assert.equal(canManageOrgMembers(T("org_admin"), "org-a"), false, "未提供 adminOrgIds 按空集合失败关闭");
  // 非管理员角色
  for (const role of ["org_member", "internal_member", "ops", "cost_admin", "internal_readonly", "machine", null]) {
    assert.equal(canManageOrgMembers(T(role, { adminOrgIds: ["org-a"] }), "org-a"), false, String(role));
    assert.equal(canManageOrgInvites(T(role, { adminOrgIds: ["org-a"] }), "org-a"), false, String(role));
  }
  // 动作缺失不放开
  assert.equal(canManageOrgMembers(T("org_admin", { actions: [], adminOrgIds: ["org-a"] }), "org-a"), false);
  assert.equal(canManageOrgInvites(T("org_admin", { actions: ["team.write"], adminOrgIds: ["org-a"] }), "org-a"), false);

  const orgDetail = readSource("pages/OrganizationDetail.tsx");
  assert.match(orgDetail, /import\s*\{[^}]*canManageOrgInvites[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(orgDetail, /canManageOrgMembers\(permissions,\s*id\)/, "组织详情组织成员入口按当前组织 id 判定");
  assert.match(orgDetail, /canManageOrgInvites\(permissions,\s*id\)/, "组织详情组织邀请入口按当前组织 id 判定");
  assert.equal(/canInvite\s*=\s*can\("org\.invite"\)/.test(orgDetail), false, "组织邀请入口不得只按 org.invite 动作决定");

  const userDetail = readSource("pages/UserDetail.tsx");
  assert.match(userDetail, /canManageOrgMembers\(permissions,\s*org\.organization_id\)/, "用户详情组织行按行组织判定");
  assert.match(userDetail, /canWriteOrgMember \? <Button[\s\S]{0,160}?加入组织/, "加入组织入口受统一判定控制");
  const sheet = readSource("components/app/MembershipFormSheet.tsx");
  assert.match(sheet, /scopedOrgOptions\(permissions,\s*orgs\)/, "加入组织表单组织选项按 adminOrgIds 限定");
  assert.match(sheet, /usePermissions\(\)/, "成员表单从权限上下文取当前账号与权限");
});

test("AC-2 AC-4 团队本身与团队成员判定：canManageTeam 按 adminOrgIds，canManageTeamMembers 补 internal_member 团队管理员", () => {
  const { canManageTeam, canManageTeamMembers } = permissionsModule;
  const adminA = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  assert.equal(canManageTeam(T("platform_admin"), "org-x"), true);
  assert.equal(canManageTeam(adminA, "org-a"), true);
  assert.equal(canManageTeam(adminA, "org-b"), false);
  assert.equal(canManageTeam(adminA), true, "顶层新建团队在有管理组织时可显示");
  assert.equal(canManageTeam(T("org_admin", { adminOrgIds: [], managedTeamIds: [] }), "org-a"), false);
  assert.equal(canManageTeam(T("org_admin"), "org-a"), false, "无 adminOrgIds 失败关闭");
  for (const role of ["org_member", "internal_member", "ops", "cost_admin", "internal_readonly", "machine", null]) {
    assert.equal(canManageTeam(T(role, { managedTeamIds: ["tm-a"] }), "org-a"), false, `canManageTeam ${role}`);
  }
  assert.equal(canManageTeam(T("org_admin", { actions: ["key.write"], adminOrgIds: ["org-a"] }), "org-a"), false, "缺少 team.write 不放开");

  const teamCtx = (overrides = {}) => ({ teamEnabled: true, members: TEAM_MEMBERS, teamOrgId: "org-a", ...overrides });
  const otherMembers = [{ user_id: "acct-other", role: "user", enabled: true }];
  // 平台超管
  assert.equal(canManageTeamMembers(T("platform_admin"), teamCtx({ teamOrgId: "org-x" })), true);
  // 组织管理员仅 adminOrgIds 内团队
  assert.equal(canManageTeamMembers(adminA, teamCtx()), true);
  assert.equal(
    canManageTeamMembers(adminA, teamCtx({ teamOrgId: "org-b", members: otherMembers })),
    false,
    "非管理组织且非该团队管理员不显示"
  );
  // 混合场景：org_admin 的 adminOrgIds 只有 org-a，但在 B 组织是启用中团队管理员（members 显示本人 admin）
  assert.equal(
    canManageTeamMembers(adminA, teamCtx({ teamOrgId: "org-b" })),
    true,
    "Q1：非管理员绑定组织按团队管理员规则放行团队成员维护"
  );
  assert.equal(
    canManageTeamMembers(adminA, teamCtx({ teamOrgId: "org-b", teamEnabled: false })),
    false,
    "团队停用时不显示团队成员维护"
  );
  // org_member 团队管理员
  assert.equal(
    canManageTeamMembers(T("org_member", { managedTeamIds: ["tm-a"] }), teamCtx()),
    true
  );
  assert.equal(
    canManageTeamMembers(T("org_member", { accountId: "acct-other" }), teamCtx()),
    false
  );
  assert.equal(
    canManageTeamMembers(T("org_member"), teamCtx({ teamEnabled: false })),
    false
  );
  assert.equal(
    canManageTeamMembers(T("org_member", { accountId: "acct-off-admin" }), teamCtx()),
    false
  );
  // Q5：internal_member 团队管理员补齐（与后端 is_team_admin 同口径）
  assert.equal(
    canManageTeamMembers(T("internal_member", { managedTeamIds: ["tm-a"] }), teamCtx()),
    true,
    "internal_member 启用中团队管理员应可见团队成员维护入口"
  );
  assert.equal(
    canManageTeamMembers(T("internal_member", { accountId: "acct-other", managedTeamIds: ["tm-a"] }), teamCtx()),
    false
  );
  assert.equal(
    canManageTeamMembers(T("internal_member", { managedTeamIds: ["tm-a"] }), teamCtx({ teamEnabled: false })),
    false
  );
  // 负向角色与动作缺失
  for (const role of ["ops", "cost_admin", "internal_readonly", "machine", null]) {
    assert.equal(canManageTeamMembers(T(role), teamCtx()), false, String(role));
  }
  assert.equal(canManageTeamMembers(T("org_member", { actions: [] }), teamCtx()), false);

  const teamsPage = readSource("pages/Teams.tsx");
  assert.match(teamsPage, /import\s*\{[^}]*canManageTeam[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(teamsPage, /canManageTeam\(permissions,\s*team\.organization_id\)/, "团队列表行操作按团队所属组织判定");
  assert.equal(/const canWrite = can\("team\.write"\)/.test(teamsPage), false, "团队列表不得只按 team.write 决定写入口");

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(teamDetail, /canManageTeam\(permissions,\s*team\.organization_id\)/, "团队详情团队本身入口按团队所属组织判定");
  assert.match(teamDetail, /canManageTeamMembers\(permissions,\s*\{[\s\S]{0,240}?teamOrgId:\s*team\.organization_id/, "团队成员入口传入团队所属组织与启用状态/成员");
  assert.match(teamDetail, /canManageProject\(permissions,\s*team\.organization_id,\s*team\.id\)/, "团队详情新建项目按本团队判定");

  const teamForm = readSource("components/app/TeamFormSheet.tsx");
  assert.match(teamForm, /allowIndependentTeam\(permissions\)/, "团队表单独立团队选项按角色/能力显隐");
  assert.match(teamForm, /scopedOrgOptions\(permissions,\s*orgs\)/, "团队表单组织选项限 adminOrgIds");
  assert.match(teamForm, /adminOrgIds/, "组织管理员新建团队默认本组织");
});

test("AC-2 AC-4 团队邀请入口：按 team.invite 且组织管理员范围或本团队启用中团队管理员", () => {
  const { canManageTeamInvites } = permissionsModule;
  assert.equal(typeof canManageTeamInvites, "function", "permissions.ts 应导出 canManageTeamInvites");
  const teamCtx = (overrides = {}) => ({ teamEnabled: true, members: TEAM_MEMBERS, teamOrgId: "org-a", ...overrides });
  assert.equal(canManageTeamInvites(T("platform_admin"), teamCtx({ teamOrgId: "org-x" })), true);
  assert.equal(canManageTeamInvites(T("org_admin", { adminOrgIds: ["org-a"] }), teamCtx()), true);
  assert.equal(canManageTeamInvites(T("org_admin", { adminOrgIds: ["org-a"] }), teamCtx({ teamOrgId: "org-b" })), false);
  assert.equal(canManageTeamInvites(T("org_member"), teamCtx()), true, "本团队启用中团队管理员可邀请");
  assert.equal(canManageTeamInvites(T("org_member", { accountId: "acct-other" }), teamCtx()), false);
  assert.equal(canManageTeamInvites(T("internal_member"), teamCtx()), true, "internal_member 团队管理员可邀请");
  assert.equal(canManageTeamInvites(T("internal_member", { accountId: "acct-other" }), teamCtx()), false);
  assert.equal(canManageTeamInvites(T("org_member"), teamCtx({ teamEnabled: false })), false, "停用团队不显示邀请入口");
  for (const role of ["ops", "cost_admin", "internal_readonly", "machine", null]) {
    assert.equal(canManageTeamInvites(T(role), teamCtx()), false, String(role));
  }
  assert.equal(
    canManageTeamInvites(T("org_member", { actions: ["team.write"] }), teamCtx()),
    false,
    "缺少 team.invite 动作不放开"
  );

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(teamDetail, /canManageTeamInvites\(permissions,\s*\{/, "团队详情邀请入口用统一团队邀请判定");
  assert.equal(/const canInvite\s*=\s*can\("team\.invite"\)/.test(teamDetail), false, "团队邀请不得只按 team.invite 动作决定");
  assert.match(teamDetail, /canInvite \? \([\s\S]{0,400}?邀请记录/, "邀请记录区块与入口同判定");
});

test("AC-2 AC-4 项目入口判定：平台超管/组织管理员范围或 managedTeamIds，列表/详情/批量逐行判定", () => {
  const { canManageProject, canCreateProject } = permissionsModule;
  assert.equal(typeof canManageProject, "function");
  assert.equal(typeof canCreateProject, "function");
  const adminA = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: ["tm-b"] });
  assert.equal(canManageProject(T("platform_admin"), "org-x", null), true);
  assert.equal(canManageProject(adminA, "org-a", "tm-a"), true);
  assert.equal(canManageProject(adminA, "org-b", "tm-b"), true, "混合组织管理员在 B 组织是团队管理员时按 managedTeamIds 放行");
  assert.equal(canManageProject(adminA, "org-b", "tm-b2"), false);
  assert.equal(canManageProject(T("org_member", { managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), true);
  assert.equal(canManageProject(T("org_member", { managedTeamIds: ["tm-a"] }), "org-a", "tm-a2"), false);
  assert.equal(canManageProject(T("internal_member", { managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), true);
  assert.equal(canManageProject(T("org_admin", { adminOrgIds: [] }), "org-a", "tm-a"), false);
  for (const role of ["ops", "cost_admin", "internal_readonly", "machine", null]) {
    assert.equal(canManageProject(T(role, { managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), false, String(role));
  }
  assert.equal(canManageProject(T("org_member", { actions: [], managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), false);

  assert.equal(canCreateProject(T("platform_admin")), true);
  assert.equal(canCreateProject(T("org_admin", { adminOrgIds: ["org-a"] })), true);
  assert.equal(canCreateProject(T("org_admin", { adminOrgIds: [] })), false);
  assert.equal(canCreateProject(T("org_member", { managedTeamIds: ["tm-a"] })), false, "团队管理员从 TeamDetail 本团队新建，列表顶部不显示");
  assert.equal(canCreateProject(T("internal_member", { managedTeamIds: ["tm-a"] })), false);

  const projects = readSource("pages/Projects.tsx");
  assert.match(projects, /import\s*\{[^}]*canManageProject[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(projects, /canCreateProject\(permissions\)/, "Projects 顶部新建仅平台超管/组织管理员");
  assert.match(projects, /canManageProject\(permissions,\s*project\.organization_id,\s*project\.team_id\)/, "行内编辑/启停按行团队判定");
  assert.equal(/const canWrite = can\("project\.write"\)/.test(projects), false, "Projects 不得只按 project.write 决定写入口");
  assert.ok(
    (projects.match(/canManageProject\(permissions/g) || []).length >= 2,
    "项目列表行内操作与批量操作均按 canManageProject 逐行判定"
  );

  const projectDetail = readSource("pages/ProjectDetail.tsx");
  assert.match(projectDetail, /import\s*\{[^}]*canManageProject[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(projectDetail, /canManageProject\(permissions,\s*project\.organization_id,\s*project\.team_id\)/, "项目详情写入口按 project.team_id 判定");
  assert.match(projectDetail, /canKeyWrite && project\.team_id/, "项目密钥入口保留 key.write 与团队条件");
});

test("AC-2 AC-4 密钥入口判定：平台超管/组织管理员范围或 managedTeamIds，列表/详情/签发表单归属限制", () => {
  const { canManageKey, canIssueKeys, keyFormGrantTypes, keyFormTeamOptions } = permissionsModule;
  assert.equal(typeof canManageKey, "function");
  assert.equal(typeof canIssueKeys, "function");
  assert.equal(typeof keyFormGrantTypes, "function");
  assert.equal(typeof keyFormTeamOptions, "function");
  const adminA = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  assert.equal(canManageKey(T("platform_admin"), null, null), true);
  assert.equal(canManageKey(adminA, "org-a", "tm-a"), true);
  assert.equal(canManageKey(adminA, "org-a", null), true, "组织管理员的个人/Agent 密钥按组织判定");
  assert.equal(canManageKey(adminA, "org-b", "tm-b"), false);
  assert.equal(canManageKey(T("org_member", { managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), true);
  assert.equal(canManageKey(T("org_member", { managedTeamIds: ["tm-a"] }), "org-a", "tm-a2"), false);
  assert.equal(canManageKey(T("org_member", { managedTeamIds: ["tm-a"] }), "org-a", null), false);
  assert.equal(canManageKey(T("internal_member", { managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), true);
  assert.equal(canManageKey(T("org_admin", { adminOrgIds: [] }), "org-a", "tm-a"), false);
  for (const role of ["ops", "cost_admin", "internal_readonly", "machine", null]) {
    assert.equal(canManageKey(T(role, { managedTeamIds: ["tm-a"] }), "org-a", "tm-a"), false, String(role));
  }
  assert.equal(canManageKey(T("org_admin", { actions: ["team.write"], adminOrgIds: ["org-a"] }), "org-a", "tm-a"), false);

  assert.equal(canIssueKeys(T("platform_admin")), true);
  assert.equal(canIssueKeys(T("org_admin", { adminOrgIds: ["org-a"] })), true);
  assert.equal(canIssueKeys(T("org_member", { managedTeamIds: ["tm-a"] })), true, "有管理团队的绑定团队管理员显示顶部签发");
  assert.equal(canIssueKeys(T("internal_member", { managedTeamIds: ["tm-a"] })), true);
  assert.equal(canIssueKeys(T("org_member", { managedTeamIds: [] })), false, "无管理团队的绑定成员不显示顶部签发");
  assert.equal(canIssueKeys(T("org_admin", { adminOrgIds: [], managedTeamIds: [] })), false, "读取失败空集合隐藏签发");
  assert.equal(canIssueKeys(T("cost_admin")), false);

  assert.deepEqual(
    keyFormGrantTypes(T("platform_admin")),
    ["personal", "team_member", "service_account", "agent"]
  );
  assert.deepEqual(
    keyFormGrantTypes(T("org_admin", { adminOrgIds: ["org-a"] })),
    ["personal", "team_member", "service_account", "agent"]
  );
  assert.deepEqual(
    keyFormGrantTypes(T("org_member", { managedTeamIds: ["tm-a"] })),
    ["team_member", "service_account"],
    "绑定团队管理员签发表单归属类型限定为团队成员密钥/团队服务账号"
  );
  assert.deepEqual(keyFormGrantTypes(T("org_member", { managedTeamIds: [] })), []);
  assert.deepEqual(keyFormGrantTypes(T("org_admin", { adminOrgIds: [] })), []);

  const teams = [{ id: "tm-a" }, { id: "tm-a2" }, { id: "tm-b" }];
  assert.deepEqual(keyFormTeamOptions(T("platform_admin"), teams), teams);
  assert.deepEqual(keyFormTeamOptions(T("org_admin", { adminOrgIds: ["org-a"] }), teams), teams);
  assert.deepEqual(keyFormTeamOptions(T("org_member", { managedTeamIds: ["tm-b"] }), teams), [{ id: "tm-b" }]);
  assert.deepEqual(keyFormTeamOptions(T("internal_member", { managedTeamIds: ["tm-b"] }), teams), [{ id: "tm-b" }]);
  assert.deepEqual(keyFormTeamOptions(T("org_member", { managedTeamIds: [] }), teams), []);

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /import\s*\{[^}]*canManageKey[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(keysPage, /import\s*\{[^}]*canIssueKeys[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(keysPage, /canIssueKeys\(permissions\)/, "顶部签发入口按可签发范围显隐");
  assert.match(keysPage, /canManageKey\(permissions,\s*k\.organization_id,\s*k\.team_id\)/, "密钥行操作按密钥归属组织/团队判定");
  assert.match(keysPage, /canManageKey\(permissions,\s*row\.organization_id,\s*row\.team_id\)/, "批量吊销只对可管理密钥生效");

  const keyDetail = readSource("pages/KeyDetail.tsx");
  assert.match(keyDetail, /import\s*\{[^}]*canManageKey[^}]*\}\s*from\s*"@\/lib\/permissions"/);
  assert.match(keyDetail, /const canWrite = can\("key\.write"\)\s*&&\s*canManageKey\(permissions,\s*key\.organization_id,\s*key\.team_id\)/, "密钥详情写入口按密钥归属判定");
  assert.match(keyDetail, /\{canWrite \? \(/, "详情写入口仍统一按 canWrite 显隐");

  const projectDetail = readSource("pages/ProjectDetail.tsx");
  assert.match(
    projectDetail,
    /const canKeyWrite = can\("key\.write"\)\s*&&\s*canManageKey\(permissions,\s*project\.organization_id,\s*project\.team_id\)/,
    "项目详情签发项目密钥按项目团队判定"
  );

  const keyForm = readSource("components/app/KeyFormSheet.tsx");
  assert.match(keyForm, /keyFormGrantTypes\(permissions\)/, "签发表单归属类型按能力限定");
  assert.match(keyForm, /keyFormTeamOptions\(permissions,\s*teams\)/, "签发表单团队选项限管理团队");
  assert.match(keyForm, /scopedOrgOptions\(permissions,\s*orgs\)/, "签发表单组织选项按 adminOrgIds 限定");
  assert.match(keyForm, /GRANT_TYPES:\s*GrantType\[\]\s*=\s*\["personal",\s*"team_member",\s*"service_account",\s*"agent"\]/, "保留四类归属常量供类型推导");
  assert.match(keyForm, /GRANT_TYPES\.filter\(/, "按可签发能力过滤归属类型");
});

test("AC-2 AC-3 AC-4 组织本身与配额入口按动作显隐、无写权限角色全部隐藏、对话按 chat.use", () => {
  const {
    canManageTeam,
    canManageOrgMembers,
    canManageOrgInvites,
    canManageProject,
    canManageKey,
    canManageTeamMembers,
    canManageTeamInvites,
    canIssueKeys,
    keyFormGrantTypes,
  } = permissionsModule;
  const ctx = { teamEnabled: true, members: [{ user_id: "acct-self-482", role: "admin", enabled: true }], teamOrgId: "org-a" };
  for (const role of ["ops", "cost_admin", "internal_readonly", "machine", null]) {
    const p = T(role, { adminOrgIds: [], managedTeamIds: [] });
    assert.equal(canManageTeam(p, "org-a"), false, role);
    assert.equal(canManageOrgMembers(p, "org-a"), false, role);
    assert.equal(canManageOrgInvites(p, "org-a"), false, role);
    assert.equal(canManageProject(p, "org-a", "tm-a"), false, role);
    assert.equal(canManageKey(p, "org-a", "tm-a"), false, role);
    assert.equal(canManageTeamMembers(p, ctx), false, role);
    assert.equal(canManageTeamInvites(p, ctx), false, role);
    assert.equal(canIssueKeys(p), false, role);
    assert.deepEqual(keyFormGrantTypes(p), [], role);
  }
  // 读取失败空集合（管理员也失败关闭）
  const empty = T("org_admin", { adminOrgIds: [], managedTeamIds: [] });
  assert.equal(canManageTeam(empty, "org-a"), false);
  assert.equal(canManageOrgMembers(empty, "org-a"), false);
  assert.equal(canManageOrgInvites(empty, "org-a"), false);
  assert.equal(canManageProject(empty, "org-a", "tm-a"), false);
  assert.equal(canManageKey(empty, "org-a", "tm-a"), false);
  assert.equal(canIssueKeys(empty), false);
  // 动作缺失（权限矩阵未改）
  const noActions = T("org_admin", { actions: [], adminOrgIds: ["org-a"], managedTeamIds: ["tm-a"] });
  assert.equal(canManageTeam(noActions, "org-a"), false);
  assert.equal(canManageKey(noActions, "org-a", "tm-a"), false);

  // 组织本身/模型上限仍仅 identity.write（平台超管）；配额写仍仅 quota.write（平台超管/成本管理员）。
  for (const name of ["pages/Organizations.tsx", "pages/OrganizationDetail.tsx"]) {
    const page = readSource(name);
    assert.match(page, /const canWrite = can\("identity\.write"\)/, `${name} 组织本身写入口保持 identity.write`);
    assert.equal(/canWrite\s*=\s*true|canWrite\s*\|\|/.test(page), false, `${name} 不得绕过 identity.write`);
  }
  const orgDetail = readSource("pages/OrganizationDetail.tsx");
  assert.match(orgDetail, /canWrite=\{can\("quota\.write"\)\}/, "组织配额卡保持 quota.write 显隐（成本管理员可配组织预算）");
  const orgForm = readSource("components/app/OrganizationFormSheet.tsx");
  assert.match(orgForm, /models/, "组织模型上限编辑仍在身份写入口链路（identity.write 门控）");
  for (const [name, expected] of [
    ["pages/TeamDetail.tsx", /canWrite=\{can\("quota\.write"\)\}/],
    ["pages/ProjectDetail.tsx", /canWrite=\{can\("quota\.write"\)\}/],
    ["pages/KeyDetail.tsx", /canWrite=\{canQuota\}/],
    ["pages/UserDetail.tsx", /canWrite=\{can\("quota\.write"\)\}/],
  ]) {
    assert.match(readSource(name), expected, `${name} 配额卡保持 quota.write`);
  }
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canQuotaWrite = can\("quota\.write"\)/, "密钥列表配额入口保持 quota.write");
  // 对话入口按 chat.use
  const appShell = readSource("components/app/AppShell.tsx");
  assert.match(appShell, /const chatAllowed = permissions\.actions\.includes\("chat\.use"\)/, "对话入口按 chat.use 动作判定");
  assert.match(appShell, /\{chatAllowed \? \(/, "ChatUI 面板只在 chat.use 时渲染");
  const app = readSource("App.tsx");
  for (const [route, action] of [
    ["changes", "audit\\.read"],
    ["denied-requests", "audit\\.read"],
    ["usage", "usage\\.events\\.read"],
  ]) {
    assert.match(
      app,
      new RegExp(`path="${route}"[\\s\\S]{0,140}action="${action}"`),
      `${route} 路由按 ${action} 动作门控`
    );
  }
  // 用户详情保持仅平台超管/组织管理员，不引入团队管理员跨页判定（Q5）
  const userDetail = readSource("pages/UserDetail.tsx");
  assert.equal(/canManageTeamMembers/.test(userDetail), false, "UserDetail 不新增团队管理员判定");
});

test("AC-1 AC-2 AC-4 可见行内跨范围归属标识：前端推导与选项只使用可见组织/团队，不展示范围外标识", () => {
  const { deriveWriteScope, scopedOrgOptions, keyFormTeamOptions } = permissionsModule;
  const orgs = [{ id: "org-a" }, { id: "org-b" }, { id: "org-off" }];
  const teams = [{ id: "tm-a" }, { id: "tm-b" }, { id: "tm-b2" }];

  // self 权限接口裁剪后的嵌套数据：范围外组织/团队不在 organizations/teams 数组中，接口字段形状不变。
  const selfClipped = {
    organizations: [{ organization_id: "org-a", user_role: "org_admin", enabled: true }],
    teams: [{ team_id: "tm-a", role: "admin", enabled: true }],
    keys: [
      { id: "k-cross", team_id: null, project_id: null, subject_id: "u-shared", organization_id: "org-a" },
    ],
  };
  const teamsVisible = { teams: [{ id: "tm-a", enabled: true }, { id: "tm-b", enabled: true }] };
  assert.deepEqual(
    deriveWriteScope(T("org_admin"), selfClipped, teamsVisible),
    { adminOrgIds: ["org-a"], managedTeamIds: ["tm-a"] },
    "前端推导只用 self 返回的可见组织与启用团队，不补全范围外标识"
  );

  // 组织选项：管理员只列 adminOrgIds，非管理员空集合失败关闭（加入组织/团队/签发表单共用）。
  const adminA = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: ["tm-b"] });
  assert.deepEqual(scopedOrgOptions(adminA, orgs).map((org) => org.id), ["org-a"], "表单组织选项不展示范围外组织");
  assert.deepEqual(scopedOrgOptions(T("org_member", { managedTeamIds: ["tm-b"] }), orgs), [], "非管理员不展示组织选项");
  assert.deepEqual(scopedOrgOptions(T("internal_member", { managedTeamIds: ["tm-b"] }), orgs), []);

  // 团队选项：绑定团队管理员只列 managedTeamIds；无管理团队为空集合。
  assert.deepEqual(
    keyFormTeamOptions(T("org_member", { managedTeamIds: ["tm-b"] }), teams).map((team) => team.id),
    ["tm-b"],
    "团队管理员签发表单团队选项不展示范围外团队"
  );
  assert.deepEqual(keyFormTeamOptions(T("internal_member", { managedTeamIds: ["tm-a"] }), teams).map((team) => team.id), ["tm-a"]);
  assert.deepEqual(keyFormTeamOptions(T("org_member", { managedTeamIds: [] }), teams), []);
  assert.deepEqual(keyFormTeamOptions(T("org_admin", { adminOrgIds: [] }), teams), []);
  // 平台超管保持原始展示（全量选项）
  assert.deepEqual(scopedOrgOptions(T("platform_admin"), orgs), orgs);
  assert.deepEqual(keyFormTeamOptions(T("platform_admin"), teams), teams);
});

test("AC-2 AC-4 嵌套 enabled 数值 1/0 回归：写范围推导与团队管理员判定与布尔一致，非法值不算启用，页面写入口与角色一致", () => {
  const {
    deriveWriteScope,
    canManageTeam,
    canManageOrgMembers,
    canManageOrgInvites,
    canManageTeamMembers,
    canManageTeamInvites,
    canManageProject,
    canCreateProject,
    canManageKey,
    canIssueKeys,
    keyFormGrantTypes,
    keyFormTeamOptions,
    scopedOrgOptions,
  } = permissionsModule;
  // 真实响应里嵌套 enabled 可能是数值 1/0 或布尔 true/false；非法值 "1"/2/null/缺失都不得当成启用。
  const WRITE_ACTIONS = ["team.write", "project.write", "key.write", "org.invite", "team.invite"];
  const SELF_NUMERIC = {
    organizations: [
      { organization_id: "org-a", user_role: "org_admin", enabled: 1 },
      { organization_id: "org-b", user_role: "org_member", enabled: 1 },
      { organization_id: "org-off", user_role: "org_admin", enabled: 0 },
      { organization_id: "org-false", user_role: "org_admin", enabled: false },
      { organization_id: "org-str", user_role: "org_admin", enabled: "1" },
      { organization_id: "org-two", user_role: "org_admin", enabled: 2 },
      { organization_id: "org-null", user_role: "org_admin", enabled: null },
      { organization_id: "org-missing", user_role: "org_admin" },
    ],
    teams: [
      { team_id: "tm-a", role: "admin", enabled: 1 },
      { team_id: "tm-a2", role: "admin", enabled: 1 },
      { team_id: "tm-a3", role: "admin", enabled: 0 },
      { team_id: "tm-a4", role: "admin", enabled: false },
      { team_id: "tm-str", role: "admin", enabled: "1" },
      { team_id: "tm-two", role: "admin", enabled: 2 },
      { team_id: "tm-null", role: "admin", enabled: null },
      { team_id: "tm-missing", role: "admin" },
      { team_id: "tm-b", role: "user", enabled: 1 },
      { team_id: "tm-b2", role: "admin", enabled: true },
      { team_id: "tm-off", role: "admin", enabled: 1 },
      { team_id: "tm-list-str", role: "admin", enabled: true },
      { team_id: "tm-list-num", role: "admin", enabled: true },
      { team_id: "tm-list-null", role: "admin", enabled: true },
      { team_id: "tm-list-missing", role: "admin", enabled: true },
    ],
  };
  const TEAMS_NUMERIC = {
    teams: [
      { id: "tm-a", enabled: 1 },
      { id: "tm-a2", enabled: 0 },
      { id: "tm-a3", enabled: 1 },
      { id: "tm-a4", enabled: 1 },
      { id: "tm-str", enabled: 1 },
      { id: "tm-two", enabled: 1 },
      { id: "tm-null", enabled: 1 },
      { id: "tm-missing", enabled: 1 },
      { id: "tm-b", enabled: 1 },
      { id: "tm-b2", enabled: 1 },
      { id: "tm-off", enabled: false },
      { id: "tm-list-str", enabled: "1" },
      { id: "tm-list-num", enabled: 2 },
      { id: "tm-list-null", enabled: null },
      { id: "tm-list-missing" },
    ],
  };

  // 1) deriveWriteScope：数值 1/0 与布尔 true/false 结果一致；停用项与非法值均不纳入。
  const numericOrgAdmin = deriveWriteScope(T("org_admin"), SELF_NUMERIC, TEAMS_NUMERIC);
  assert.deepEqual(
    numericOrgAdmin,
    { adminOrgIds: ["org-a"], managedTeamIds: ["tm-a", "tm-b2"] },
    "数值 enabled=1 且角色匹配的启用组织/团队纳入；0/false 与 \"1\"/2/null/缺失不纳入；self 或团队列表任一侧停用都排除"
  );
  assert.deepEqual(
    numericOrgAdmin,
    deriveWriteScope(T("org_admin"), SELF_MIXED, TEAMS_PAYLOAD),
    "数值 1/0 夹具与布尔 true/false 夹具推导结果一致"
  );
  assert.deepEqual(
    deriveWriteScope(T("org_member"), SELF_NUMERIC, TEAMS_NUMERIC),
    { adminOrgIds: [], managedTeamIds: ["tm-a", "tm-b2"] },
    "org_member 不因嵌套 enabled=1 的 org_admin 成员行获得管理组织"
  );
  assert.deepEqual(
    deriveWriteScope(T("internal_member"), SELF_NUMERIC, TEAMS_NUMERIC),
    { adminOrgIds: [], managedTeamIds: ["tm-a", "tm-b2"] },
    "internal_member 只保留团队管理员范围"
  );
  // 全部绑定停用（无有效绑定）：管理员角色也按空集合失败关闭。
  const noBindingScope = deriveWriteScope(
    T("org_admin", { actions: WRITE_ACTIONS }),
    {
      organizations: [
        { organization_id: "org-off", user_role: "org_admin", enabled: 0 },
        { organization_id: "org-false", user_role: "org_admin", enabled: false },
        { organization_id: "org-str", user_role: "org_admin", enabled: "1" },
      ],
      teams: [
        { team_id: "tm-a3", role: "admin", enabled: 0 },
        { team_id: "tm-a4", role: "admin", enabled: false },
        { team_id: "tm-str", role: "admin", enabled: "1" },
      ],
    },
    { teams: [{ id: "tm-a3", enabled: 1 }, { id: "tm-a4", enabled: 1 }, { id: "tm-str", enabled: true }] },
  );
  assert.deepEqual(noBindingScope, { adminOrgIds: [], managedTeamIds: [] }, "停用与非法 enabled 不推导出任何写范围");

  // 2) isActiveTeamAdmin（经团队成员/团队邀请入口）：teamEnabled 与 member.enabled 的数值/布尔口径一致。
  const ACTIVE_MEMBER = [{ user_id: "acct-self-482", role: "admin", enabled: 1 }];
  const BOOL_MEMBER = [{ user_id: "acct-self-482", role: "admin", enabled: true }];
  const teamCtx = (overrides = {}) => ({ teamEnabled: 1, members: ACTIVE_MEMBER, teamOrgId: "org-a", ...overrides });
  const memberAdmin = T("org_member", { actions: ["team.write", "team.invite"], managedTeamIds: ["tm-a"] });
  for (const teamEnabled of [true, 1]) {
    for (const members of [ACTIVE_MEMBER, BOOL_MEMBER]) {
      assert.equal(
        canManageTeamMembers(memberAdmin, teamCtx({ teamEnabled, members })),
        true,
        `启用团队（teamEnabled=${JSON.stringify(teamEnabled)}）的启用中团队管理员可见成员入口`
      );
      assert.equal(
        canManageTeamInvites(memberAdmin, teamCtx({ teamEnabled, members })),
        true,
        `启用团队（teamEnabled=${JSON.stringify(teamEnabled)}）的启用中团队管理员可见邀请入口`
      );
    }
  }
  for (const teamEnabled of [false, 0, "1", 2, null, undefined]) {
    assert.equal(
      canManageTeamMembers(memberAdmin, teamCtx({ teamEnabled })),
      false,
      `teamEnabled=${JSON.stringify(teamEnabled)} 不算启用`
    );
    assert.equal(
      canManageTeamInvites(memberAdmin, teamCtx({ teamEnabled })),
      false,
      `teamEnabled=${JSON.stringify(teamEnabled)} 不算启用（邀请）`
    );
  }
  for (const enabled of [false, 0, "1", 2, null, undefined]) {
    const members = [{ user_id: "acct-self-482", role: "admin", enabled }];
    assert.equal(canManageTeamMembers(memberAdmin, teamCtx({ members })), false, `member.enabled=${JSON.stringify(enabled)} 不算启用`);
    assert.equal(canManageTeamInvites(memberAdmin, teamCtx({ members })), false, `member.enabled=${JSON.stringify(enabled)} 不算启用（邀请）`);
  }
  assert.equal(
    canManageTeamMembers(memberAdmin, teamCtx({ members: [{ user_id: "acct-self-482", role: "user", enabled: 1 }] })),
    false,
    "非 admin 团队角色即使 enabled=1 也不可见成员入口"
  );
  assert.equal(
    canManageTeamMembers(memberAdmin, teamCtx({ members: [{ user_id: "acct-other", role: "admin", enabled: 1 }] })),
    false,
    "其他账号的团队管理员关系不放开"
  );
  // internal_member 团队管理员与 org_admin 在非管理组织的团队成员管理员分支同样按 1/0 与布尔判定。
  const internalTeamAdmin = T("internal_member", { actions: ["team.write", "team.invite"], accountId: "acct-self-482" });
  const mixedOrgAdmin = T("org_admin", { actions: ["team.write", "team.invite"], adminOrgIds: ["org-a"], accountId: "acct-self-482" });
  const otherOrgCtx = (overrides = {}) => ({ teamEnabled: 1, members: ACTIVE_MEMBER, teamOrgId: "org-b", ...overrides });
  for (const viewer of [internalTeamAdmin, mixedOrgAdmin]) {
    assert.equal(canManageTeamMembers(viewer, otherOrgCtx()), true, `${viewer.role} 在本团队启用中团队管理员可见成员入口`);
    assert.equal(canManageTeamMembers(viewer, otherOrgCtx({ teamEnabled: 0 })), false, `${viewer.role} 停用团队不可见成员入口`);
    assert.equal(canManageTeamMembers(viewer, otherOrgCtx({ teamEnabled: false })), false, `${viewer.role} 停用团队不可见成员入口（布尔）`);
    assert.equal(
      canManageTeamMembers(viewer, otherOrgCtx({ members: [{ user_id: "acct-self-482", role: "admin", enabled: 0 }] })),
      false,
      `${viewer.role} 停用成员关系不可见成员入口`
    );
    assert.equal(
      canManageTeamMembers(viewer, otherOrgCtx({ members: [{ user_id: "acct-self-482", role: "admin", enabled: false }] })),
      false,
      `${viewer.role} 停用成员关系不可见成员入口（布尔）`
    );
  }
  assert.equal(canManageTeamInvites(internalTeamAdmin, otherOrgCtx()), true, "internal_member 启用中团队管理员可见邀请入口");
  assert.equal(canManageTeamInvites(internalTeamAdmin, otherOrgCtx({ teamEnabled: 0 })), false, "internal_member 停用团队不可见邀请入口");
  assert.equal(
    canManageTeamInvites(internalTeamAdmin, otherOrgCtx({ members: [{ user_id: "acct-self-482", role: "admin", enabled: 0 }] })),
    false,
    "internal_member 停用成员关系不可见邀请入口"
  );
  assert.equal(
    canManageTeamInvites(mixedOrgAdmin, otherOrgCtx()),
    false,
    "org_admin 团队邀请仍限管理组织（非管理组织不因团队管理员关系放开，沿用既有口径）"
  );

  // 3) org-a 管理员用数值 1/0 夹具推导出的写范围：组织/团队/项目/密钥写入口可见。
  const orgAdminA = T("org_admin", { actions: WRITE_ACTIONS, ...numericOrgAdmin });
  assert.equal(canManageTeam(orgAdminA), true, "有管理组织时「新建团队」入口可见");
  assert.equal(canManageTeam(orgAdminA, "org-a"), true, "本组织团队行编辑/停用/删除入口可见");
  assert.equal(canManageTeam(orgAdminA, "org-b"), false, "非管理组织团队行不显示写入口");
  assert.equal(canManageTeam(orgAdminA, "org-off"), false, "停用绑定组织不显示团队写入口");
  assert.equal(canManageOrgMembers(orgAdminA, "org-a"), true, "本组织成员写入口可见");
  assert.equal(canManageOrgMembers(orgAdminA, "org-b"), false, "非管理组织成员写入口不可见");
  assert.equal(canManageOrgInvites(orgAdminA, "org-a"), true, "本组织邀请入口可见");
  assert.equal(canManageOrgInvites(orgAdminA, "org-b"), false, "非管理组织邀请入口不可见");
  assert.equal(canCreateProject(orgAdminA), true, "项目列表「新建项目」入口可见");
  assert.equal(canManageProject(orgAdminA, "org-a", "tm-a"), true, "本组织项目行编辑/停用入口可见");
  assert.equal(canManageProject(orgAdminA, "org-b", "tm-b"), false, "非管理组织项目行不显示写入口");
  assert.equal(canIssueKeys(orgAdminA), true, "密钥列表「签发 Key」入口可见");
  assert.equal(canManageKey(orgAdminA, "org-a", "tm-a"), true, "本组织密钥行吊销入口可见");
  assert.equal(canManageKey(orgAdminA, "org-a", null), true, "本组织个人/Agent 密钥行可管理");
  assert.equal(canManageKey(orgAdminA, "org-b", "tm-b"), false, "非管理组织密钥行不显示写入口");
  assert.deepEqual(keyFormGrantTypes(orgAdminA), ["personal", "team_member", "service_account", "agent"], "组织管理员签发表单四类归属可用");
  assert.deepEqual(keyFormTeamOptions(orgAdminA, [{ id: "tm-a" }, { id: "tm-b" }]), [{ id: "tm-a" }, { id: "tm-b" }], "组织管理员签发团队选项全量");
  assert.deepEqual(scopedOrgOptions(orgAdminA, [{ id: "org-a" }, { id: "org-b" }]), [{ id: "org-a" }], "组织选项只列管理组织");
  assert.equal(canManageTeamMembers(orgAdminA, teamCtx({ teamOrgId: "org-a" })), true, "本组织团队成员写入口可见");
  assert.equal(canManageTeamInvites(orgAdminA, teamCtx({ teamOrgId: "org-a" })), true, "本组织团队邀请入口可见");

  // 4) 团队管理员（org_member / internal_member）只靠 managedTeamIds 的团队/项目/密钥/成员入口可见，组织入口不可见。
  for (const role of ["org_member", "internal_member"]) {
    const derived = deriveWriteScope(T(role, { actions: WRITE_ACTIONS }), SELF_NUMERIC, TEAMS_NUMERIC);
    const teamAdmin = T(role, { actions: WRITE_ACTIONS, ...derived });
    assert.deepEqual(derived, { adminOrgIds: [], managedTeamIds: ["tm-a", "tm-b2"] }, `${role} 数值夹具写范围`);
    assert.equal(canManageTeam(teamAdmin, "org-a"), false, `${role} 团队本身入口不可见`);
    assert.equal(canManageOrgMembers(teamAdmin, "org-a"), false, `${role} 组织成员入口不可见`);
    assert.equal(canManageOrgInvites(teamAdmin, "org-a"), false, `${role} 组织邀请入口不可见`);
    assert.equal(canCreateProject(teamAdmin), false, `${role} 项目列表顶部新建入口不可见（团队详情内新建）`);
    assert.equal(canManageProject(teamAdmin, "org-a", "tm-a"), true, `${role} 管理团队项目写入口可见`);
    assert.equal(canManageProject(teamAdmin, "org-x", "tm-b2"), true, `${role} 第二个管理团队项目写入口可见`);
    assert.equal(canManageProject(teamAdmin, "org-x", "tm-a2"), false, `${role} 团队列表判停用的团队项目写入口不可见`);
    assert.equal(canManageProject(teamAdmin, "org-x", "tm-off"), false, `${role} 停用团队项目写入口不可见`);
    assert.equal(canManageKey(teamAdmin, "org-a", "tm-a"), true, `${role} 管理团队密钥行写入口可见`);
    assert.equal(canManageKey(teamAdmin, "org-a", "tm-a2"), false, `${role} 非管理团队密钥行写入口不可见`);
    assert.equal(canManageKey(teamAdmin, "org-a", null), false, `${role} 非团队密钥行写入口不可见`);
    assert.equal(canIssueKeys(teamAdmin), true, `${role} 有管理团队时顶部签发 Key 可见`);
    assert.deepEqual(keyFormGrantTypes(teamAdmin), ["team_member", "service_account"], `${role} 签发归属限团队成员密钥/团队服务账号`);
    assert.deepEqual(
      keyFormTeamOptions(teamAdmin, [{ id: "tm-a" }, { id: "tm-a2" }, { id: "tm-off" }, { id: "tm-b2" }]),
      [{ id: "tm-a" }, { id: "tm-b2" }],
      `${role} 签发团队选项只列管理团队`
    );
    assert.deepEqual(scopedOrgOptions(teamAdmin, [{ id: "org-a" }]), [], `${role} 组织选项失败关闭`);
    assert.equal(canManageTeamMembers(teamAdmin, teamCtx({ teamOrgId: "org-a" })), true, `${role} 管理团队成员入口可见`);
    assert.equal(canManageTeamInvites(teamAdmin, teamCtx({ teamOrgId: "org-a" })), true, `${role} 管理团队邀请入口可见`);
  }

  // 5) 普通成员、非团队管理员的内部成员与无绑定：写入口全部不可见。
  const plainSelf = {
    organizations: [{ organization_id: "org-a", user_role: "org_member", enabled: 1 }],
    teams: [{ team_id: "tm-a", role: "user", enabled: 1 }],
  };
  const plainTeams = { teams: [{ id: "tm-a", enabled: 1 }] };
  for (const role of ["org_member", "internal_member"]) {
    const plainDerived = deriveWriteScope(T(role, { actions: WRITE_ACTIONS }), plainSelf, plainTeams);
    const plain = T(role, { actions: WRITE_ACTIONS, ...plainDerived });
    assert.deepEqual(plainDerived, { adminOrgIds: [], managedTeamIds: [] }, `${role} 普通成员无写范围`);
    assert.equal(canManageTeam(plain, "org-a"), false, `${role} 普通成员团队写入口不可见`);
    assert.equal(canManageOrgMembers(plain, "org-a"), false, `${role} 普通成员组织成员入口不可见`);
    assert.equal(canManageOrgInvites(plain, "org-a"), false, `${role} 普通成员组织邀请入口不可见`);
    assert.equal(canCreateProject(plain), false, `${role} 普通成员新建项目入口不可见`);
    assert.equal(canManageProject(plain, "org-a", "tm-a"), false, `${role} 普通成员项目写入口不可见`);
    assert.equal(canManageKey(plain, "org-a", "tm-a"), false, `${role} 普通成员密钥写入口不可见`);
    assert.equal(canIssueKeys(plain), false, `${role} 普通成员签发 Key 入口不可见`);
    assert.deepEqual(keyFormGrantTypes(plain), [], `${role} 普通成员无签发归属类型`);
    assert.deepEqual(keyFormTeamOptions(plain, [{ id: "tm-a" }]), [], `${role} 普通成员无签发团队选项`);
    assert.equal(
      canManageTeamMembers(plain, teamCtx({ members: [{ user_id: "acct-self-482", role: "user", enabled: 1 }] })),
      false,
      `${role} 普通成员团队成员写入口不可见`
    );
    assert.equal(
      canManageTeamInvites(plain, teamCtx({ members: [{ user_id: "acct-self-482", role: "user", enabled: 1 }] })),
      false,
      `${role} 普通成员团队邀请入口不可见`
    );
  }
  const noBinding = T("org_admin", { actions: WRITE_ACTIONS, ...noBindingScope });
  assert.equal(canManageTeam(noBinding), false, "无绑定「新建团队」不可见");
  assert.equal(canManageTeam(noBinding, "org-off"), false, "无绑定团队行写入口不可见");
  assert.equal(canManageOrgMembers(noBinding, "org-off"), false, "无绑定组织成员入口不可见");
  assert.equal(canManageOrgInvites(noBinding, "org-off"), false, "无绑定组织邀请入口不可见");
  assert.equal(canCreateProject(noBinding), false, "无绑定新建项目入口不可见");
  assert.equal(canManageProject(noBinding, "org-off", "tm-a3"), false, "无绑定项目写入口不可见");
  assert.equal(canManageKey(noBinding, "org-off", "tm-a3"), false, "无绑定密钥写入口不可见");
  assert.equal(canIssueKeys(noBinding), false, "无绑定签发 Key 入口不可见");
  assert.deepEqual(keyFormGrantTypes(noBinding), [], "无绑定无签发归属类型");
  assert.deepEqual(keyFormTeamOptions(noBinding, [{ id: "tm-a3" }]), [], "无绑定无签发团队选项");
  assert.equal(canManageTeamMembers(noBinding, teamCtx({ teamOrgId: "org-off", members: [] })), false, "无绑定团队成员入口不可见");
  assert.equal(canManageTeamInvites(noBinding, teamCtx({ teamOrgId: "org-off", members: [] })), false, "无绑定团队邀请入口不可见");

  // 6) 页面写入口接线存在性：判定结果对应的按钮确实由上述门控变量包裹（不渲染 React，沿用源码接线断言）。
  const teamsPage = readSource("pages/Teams.tsx");
  assert.match(teamsPage, /const canCreateTeam = canManageTeam\(permissions\)/, "Teams 新建团队门控");
  assert.match(teamsPage, /\{canCreateTeam \? \([\s\S]{0,320}?新建团队/, "Teams 新建团队按钮受门控");
  assert.match(
    teamsPage,
    /\{canManageTeam\(permissions, team\.organization_id\) \? \(\s*<>[\s\S]{0,520}?编辑<\/Button>[\s\S]{0,360}?\{team\.enabled \? "停用" : "启用"\}/,
    "Teams 行内编辑/停用入口受逐团队门控"
  );

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(teamDetail, /const canWriteTeam = canManageTeam\(permissions, team\.organization_id\)/, "TeamDetail 团队本身门控");
  assert.match(
    teamDetail,
    /\{canWriteTeam \? \(\s*<>[\s\S]{0,420}?编辑团队<\/Button>[\s\S]{0,360}?\{team\.enabled \? "停用" : "启用"\}[\s\S]{0,360}?删除<\/Button>/,
    "TeamDetail 编辑/停用/删除团队入口受门控"
  );
  assert.match(
    teamDetail,
    /const canWriteProject = can\("project\.write"\) && canManageProject\(permissions, team\.organization_id, team\.id\)/,
    "TeamDetail 新建项目门控"
  );
  assert.match(teamDetail, /\{canWriteProject \? <Button[\s\S]{0,160}?新建项目<\/Button>/, "TeamDetail 新建项目入口受门控");
  assert.match(
    teamDetail,
    /const canManageMembers = canManageTeamMembers\(permissions, \{\s*teamEnabled: team\.enabled,\s*members: data\.members,\s*teamOrgId: team\.organization_id,/,
    "TeamDetail 成员入口把团队 enabled 数值/布尔原样交给统一判定"
  );
  assert.match(teamDetail, /\{canManageMembers \? <Button[\s\S]{0,260}?添加成员<\/Button>/, "TeamDetail 添加成员入口受门控");
  assert.match(teamDetail, /\{canInvite \? \(\s*<Button[\s\S]{0,360}?邀请成员/, "TeamDetail 邀请成员入口受门控");

  const projectsPage = readSource("pages/Projects.tsx");
  assert.match(projectsPage, /\{canCreateProject\(permissions\) \? \([\s\S]{0,260}?新建项目/, "Projects 新建项目入口受门控");
  assert.match(
    projectsPage,
    /\{canManageProject\(permissions, project\.organization_id, project\.team_id\) \? \(\s*<>[\s\S]{0,420}?编辑<\/Button>[\s\S]{0,760}?\{project\.enabled \? "停用" : "启用"\}/,
    "Projects 行内编辑/停用入口受逐行门控"
  );

  const projectDetail = readSource("pages/ProjectDetail.tsx");
  assert.match(
    projectDetail,
    /const canWrite = can\("project\.write"\) && canManageProject\(permissions, project\.organization_id, project\.team_id\)/,
    "ProjectDetail 项目写门控"
  );
  assert.match(
    projectDetail,
    /\{canKeyWrite && project\.team_id \? \([\s\S]{0,420}?编辑项目<\/Button>[\s\S]{0,420}?\{project\.enabled \? "停用" : "启用"\}[\s\S]{0,360}?删除<\/Button>/,
    "ProjectDetail 签发项目密钥/编辑/停用/删除入口同属写入口"
  );

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canWrite = can\("key\.write"\) && canIssueKeys\(permissions\)/, "Keys 顶部签发入口门控");
  assert.match(keysPage, /\{canWrite \? \(\s*<>[\s\S]{0,720}?签发 Key/, "Keys 顶部签发 Key 入口受门控");
  const keyRowGate = keysPage.indexOf('const canWrite = can("key.write") && canManageKey(permissions, k.organization_id, k.team_id);');
  assert.ok(keyRowGate >= 0, "Keys 行内写入口按密钥归属门控");
  const keyRowBlock = keysPage.slice(keyRowGate, keysPage.indexOf("</TableRow>", keyRowGate));
  assert.match(keyRowBlock, /\{canWrite \? \(\s*<Button[\s\S]{0,600}?吊销/, "Keys 行内吊销入口受密钥归属门控");

  const orgDetail = readSource("pages/OrganizationDetail.tsx");
  assert.match(orgDetail, /const canWriteMember = canManageOrgMembers\(permissions, id\)/, "OrganizationDetail 组织成员入口门控");
  assert.match(orgDetail, /\{canWriteMember \? <Button[\s\S]{0,260}?添加成员<\/Button>/, "OrganizationDetail 添加成员入口受门控");
  assert.match(orgDetail, /\{canInvite \? \(\s*<Button[\s\S]{0,360}?邀请成员/, "OrganizationDetail 邀请成员入口受门控");
});
