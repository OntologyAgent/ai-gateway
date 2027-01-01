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
