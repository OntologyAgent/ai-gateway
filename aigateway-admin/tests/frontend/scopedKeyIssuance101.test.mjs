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

// 议题 #101：绑定范围内签发并管理密钥（前端入口与签发表单收紧，Q6；含 #535）。
// 测试方案：docs/test/101-绑定范围内签发并管理密钥.md
// React 组件不在本进程渲染：归属类型/选项推导用纯函数断言，页面与表单接线用源码断言；
// 页面交互与截图由人工验收（FM-18/FM-19/FM-20/FM-21）覆盖。
const permissionsModule = await import("../../src/lib/permissions.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const ALL_ACTIONS = [
  "identity.read",
  "key.read",
  "key.write",
  "team.write",
  "project.write",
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
  accountId: "acct-self-101",
  ...extra,
});

const ORGS = [
  { id: "org-a", enabled: true, name: "研发部", kind: "internal" },
  { id: "org-b", enabled: true, name: "外部组织", kind: "external" },
  { id: "org-off", enabled: false, name: "已停用组织", kind: "internal" },
];

const TEAMS = [
  { id: "tm-a", organization_id: "org-a", enabled: true, name: "团队 A" },
  { id: "tm-a2", organization_id: "org-a", enabled: true, name: "团队 A2" },
  { id: "tm-b", organization_id: "org-b", enabled: true, name: "团队 B" },
  { id: "tm-b2", organization_id: "org-b", enabled: true, name: "团队 B2" },
  { id: "tm-indep", organization_id: null, enabled: true, name: "独立团队" },
];

const USERS = [
  { id: "u-a", enabled: true, org_ids: ["org-a"], team_ids: ["tm-a"] },
  { id: "u-a2", enabled: true, org_ids: ["org-a"], team_ids: ["tm-a2"] },
  { id: "u-b", enabled: true, org_ids: ["org-b"], team_ids: ["tm-b"] },
  { id: "u-shared", enabled: true, org_ids: ["org-a", "org-b"], team_ids: ["tm-a", "tm-b"] },
  { id: "u-off", enabled: false, org_ids: ["org-a"], team_ids: ["tm-a"] },
  { id: "u-noorg", enabled: true, org_ids: [], team_ids: [] },
  { id: "u-noteam", enabled: true, org_ids: ["org-a"], team_ids: [] },
];

const ids = (items) => items.map((item) => item.id);

test("AC-3 Q6① 归属类型始终落在 effectiveGrantTypes 内：#535 团队管理员打开签发 Key 取 team_member 而非 personal", () => {
  const { resolveKeyFormGrantType, keyFormGrantTypes } = permissionsModule;
  assert.equal(typeof resolveKeyFormGrantType, "function", "permissions.ts 应导出 resolveKeyFormGrantType");

  // 平台超管
  const root = T("platform_admin");
  assert.equal(resolveKeyFormGrantType(root, undefined), "personal");
  assert.equal(resolveKeyFormGrantType(root, "agent"), "agent");
  assert.equal(resolveKeyFormGrantType(root, "not-allowed"), "personal", "不在允许集合时取第一个允许类型");

  // 组织管理员
  const orgAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  assert.equal(resolveKeyFormGrantType(orgAdmin, "team_member"), "team_member");
  assert.equal(resolveKeyFormGrantType(orgAdmin, null), "personal");

  // 团队管理员（org_member）：Keys 页面传 personal 时必须收敛为 team_member（#535）
  const teamAdmin = T("org_member", { managedTeamIds: ["tm-a"] });
  assert.deepEqual(keyFormGrantTypes(teamAdmin), ["team_member", "service_account"]);
  assert.equal(resolveKeyFormGrantType(teamAdmin, "personal"), "team_member", "团队管理员打开「签发 Key」取 team_member 而非 personal");
  assert.equal(resolveKeyFormGrantType(teamAdmin, undefined), "team_member");
  assert.equal(resolveKeyFormGrantType(teamAdmin, "service_account"), "service_account");
  assert.equal(resolveKeyFormGrantType(teamAdmin, "agent"), "team_member", "不允许的 Agent 收敛到第一个允许类型");

  // internal_member 仅在具备 key.write 且管理团队时可用团队两类（真实矩阵无 key.write）
  const internalWithWrite = T("internal_member", { managedTeamIds: ["tm-a"] });
  assert.equal(resolveKeyFormGrantType(internalWithWrite, "personal"), "team_member");
  const internalNoWrite = T("internal_member", { managedTeamIds: ["tm-a"], actions: ["identity.read", "key.read"] });
  assert.equal(resolveKeyFormGrantType(internalNoWrite, "team_member"), null);

  // 允许集合为空 → 返回 null（不打开、不渲染提交、不产出 op）
  for (const perms of [
    T("org_admin", { adminOrgIds: [] }),
    T("org_member", { managedTeamIds: [] }),
    T("ops"),
    T("cost_admin"),
    T("internal_readonly"),
    T("org_admin", { actions: [] }),
  ]) {
    assert.deepEqual(keyFormGrantTypes(perms), [], `${perms.role} 无允许归属类型`);
    assert.equal(resolveKeyFormGrantType(perms, "personal"), null, `${perms.role} 不允许打开签发表单`);
  }

  // 源码接线：KeyFormSheet 用纯函数推导当前归属类型，不再无条件回退 personal；空集合不渲染提交、提交前复核归属类型。
  const keyForm = readSource("components/app/KeyFormSheet.tsx");
  assert.match(keyForm, /resolveKeyFormGrantType\(permissions/, "签发表单必须用 resolveKeyFormGrantType 收敛初始/当前归属类型");
  assert.doesNotMatch(keyForm, /grantType:\s*initialGrantType\s*\?\?\s*"personal"/, "不得再无条件下落 personal");
  assert.match(keyForm, /effectiveGrantTypes\.length\s*===?\s*0/, "允许集合为空时需显式拦截（不打开/不渲染提交）");
  assert.match(keyForm, /effectiveGrantTypes\.includes\(/, "提交/渲染前需再次确认归属类型在允许集合内");
  assert.match(keyForm, /keyFormGrantTypes\(permissions\)/, "仍以 keyFormGrantTypes 计算有效归属类型");
});

test("AC-3 Q6② keyFormTeamOptions：平台超管全量、组织管理员按管理组织或管理团队过滤、团队管理员仅管理团队", () => {
  const { keyFormTeamOptions } = permissionsModule;
  assert.equal(typeof keyFormTeamOptions, "function");

  assert.deepEqual(ids(keyFormTeamOptions(T("platform_admin"), TEAMS)), ids(TEAMS), "平台超管全量");

  const orgAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  assert.deepEqual(ids(keyFormTeamOptions(orgAdmin, TEAMS)), ["tm-a", "tm-a2"], "组织管理员只列所属组织在管理组织内的团队");

  const mixedAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: ["tm-b"] });
  assert.deepEqual(
    ids(keyFormTeamOptions(mixedAdmin, TEAMS)),
    ["tm-a", "tm-a2", "tm-b"],
    "混合角色组织管理员额外可列管理团队（跨组织 team id ∈ managedTeamIds）"
  );

  const teamAdmin = T("org_member", { managedTeamIds: ["tm-b"] });
  assert.deepEqual(ids(keyFormTeamOptions(teamAdmin, TEAMS)), ["tm-b"], "org_member 仅 managedTeamIds");
  assert.deepEqual(
    ids(keyFormTeamOptions(T("internal_member", { managedTeamIds: ["tm-a", "tm-b2"] }), TEAMS)),
    ["tm-a", "tm-b2"],
    "internal_member 仅 managedTeamIds"
  );
  assert.deepEqual(keyFormTeamOptions(T("org_member", { managedTeamIds: [] }), TEAMS), [], "无管理团队为空");
  assert.deepEqual(keyFormTeamOptions(T("org_admin", { adminOrgIds: [] }), TEAMS), [], "无管理组织为空");
  assert.deepEqual(keyFormTeamOptions(T("ops"), TEAMS), [], "无 key.write 为空");
  assert.deepEqual(keyFormTeamOptions(T("cost_admin"), TEAMS), [], "无 key.write 为空");
  assert.deepEqual(keyFormTeamOptions(T("platform_admin", { actions: ["key.read"] }), TEAMS), [], "缺 key.write 为空");

  // 独立团队（organization_id 为空）不因组织归属列给组织管理员；仅平台超管或 managedTeamIds 列入。
  assert.equal(ids(keyFormTeamOptions(orgAdmin, TEAMS)).includes("tm-indep"), false, "独立团队不在组织管理员组织过滤结果");
  assert.equal(ids(keyFormTeamOptions(T("platform_admin"), TEAMS)).includes("tm-indep"), true, "平台超管保留独立团队");

  const keyForm = readSource("components/app/KeyFormSheet.tsx");
  assert.match(keyForm, /keyFormTeamOptions\(permissions,\s*teams\)/, "签发表单团队选项使用统一过滤函数");
});

test("AC-3 Q6③ 表单选项按归属类型限定：个人/团队成员用户、组织、Agent 与独立团队、团队所属组织只读展示", () => {
  const {
    keyFormUserOptions,
    keyFormOrgOptions,
    keyFormTeamOrgOptions,
  } = permissionsModule;
  assert.equal(typeof keyFormUserOptions, "function", "permissions.ts 应导出 keyFormUserOptions");
  assert.equal(typeof keyFormOrgOptions, "function", "permissions.ts 应导出 keyFormOrgOptions");
  assert.equal(typeof keyFormTeamOrgOptions, "function", "permissions.ts 应导出 keyFormTeamOrgOptions");

  const root = T("platform_admin");
  const orgAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  const teamAdmin = T("org_member", { managedTeamIds: ["tm-b"] });

  // 个人：只列可见且启用管理组织内成员
  assert.deepEqual(
    ids(keyFormUserOptions(root, "personal", USERS, TEAMS, ORGS)),
    ["u-a", "u-a2", "u-b", "u-shared", "u-noteam"],
    "平台超管个人用户只列启用且有启用组织的成员"
  );
  assert.deepEqual(
    ids(keyFormUserOptions(orgAdmin, "personal", USERS, TEAMS, ORGS)),
    ["u-a", "u-a2", "u-shared", "u-noteam"],
    "组织管理员个人用户只列管理组织内成员（排除跨组织与停用成员）"
  );
  assert.deepEqual(keyFormUserOptions(teamAdmin, "personal", USERS, TEAMS, ORGS), [], "团队管理员不列个人用户");
  assert.deepEqual(keyFormUserOptions(T("org_admin", { adminOrgIds: [] }), "personal", USERS, TEAMS, ORGS), [], "无管理组织不列个人用户");

  // 团队成员：只列 keyFormTeams 及其中成员
  assert.deepEqual(
    ids(keyFormUserOptions(orgAdmin, "team_member", USERS, TEAMS, ORGS)),
    ["u-a", "u-a2", "u-shared"],
    "组织管理员团队成员用户只列管理组织团队内的成员"
  );
  assert.deepEqual(
    ids(keyFormUserOptions(teamAdmin, "team_member", USERS, TEAMS, ORGS)),
    ["u-b", "u-shared"],
    "团队管理员团队成员用户只列管理团队成员"
  );
  assert.deepEqual(
    ids(keyFormUserOptions(root, "team_member", USERS, TEAMS, ORGS)),
    ["u-a", "u-a2", "u-b", "u-shared"],
    "平台超管团队成员用户只列已加入启用团队的成员"
  );
  assert.deepEqual(keyFormUserOptions(orgAdmin, "service_account", USERS, TEAMS, ORGS), [], "服务账号无用户字段");
  assert.deepEqual(keyFormUserOptions(orgAdmin, "agent", USERS, TEAMS, ORGS), [], "Agent 无用户字段");

  // 个人/Agent/独立团队所属组织：可见且启用管理组织
  assert.deepEqual(ids(keyFormOrgOptions(root, ORGS)), ["org-a", "org-b"], "平台超管只列启用组织");
  assert.deepEqual(ids(keyFormOrgOptions(orgAdmin, ORGS)), ["org-a"], "组织管理员只列管理且启用的组织");
  assert.deepEqual(keyFormOrgOptions(T("org_admin", { adminOrgIds: ["org-off"] }), ORGS), [], "停用组织不作选项");
  assert.deepEqual(keyFormOrgOptions(teamAdmin, ORGS), [], "团队管理员无组织选项");
  assert.deepEqual(keyFormOrgOptions(T("ops"), ORGS), [], "无 key.write 无组织选项");

  // 团队已归属组织：始终展示该组织只读项（含 org_member 与混合角色管理团队场景，不显示空白）
  const memberTeamOrg = keyFormTeamOrgOptions(teamAdmin, ORGS, "org-a");
  assert.equal(memberTeamOrg.length, 1, "org_member 管理团队已归属组织时仍展示所属组织项");
  assert.equal(memberTeamOrg[0].id, "org-a");
  assert.equal(memberTeamOrg[0].readonly, true, "团队所属组织只读");

  const mixedAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: ["tm-b"] });
  const mixedTeamOrg = keyFormTeamOrgOptions(mixedAdmin, ORGS, "org-b");
  assert.equal(mixedTeamOrg.length, 1, "混合角色管理跨组织团队时仍展示团队所属组织项");
  assert.equal(mixedTeamOrg[0].id, "org-b");
  assert.equal(mixedTeamOrg[0].readonly, true);

  // 独立团队（无组织）→ 用 scopedEnabledOrgs 口径的可见启用组织
  assert.deepEqual(ids(keyFormTeamOrgOptions(orgAdmin, ORGS, "")), ["org-a"], "独立团队组织选项按管理组织限定");
  assert.deepEqual(ids(keyFormTeamOrgOptions(root, ORGS, null)), ["org-a", "org-b"], "平台超管独立团队可选全部启用组织");
  assert.deepEqual(keyFormTeamOrgOptions(teamAdmin, ORGS, null), [], "团队管理员独立团队无组织选项（沿用 scopedEnabledOrgs 失败关闭）");

  // 源码接线：三处选项都走纯函数；不再直接渲染全量启用组织（Agent 所属组织曾用 enabledOrgs）
  const keyForm = readSource("components/app/KeyFormSheet.tsx");
  assert.match(keyForm, /keyFormUserOptions\(permissions/, "签发表单用户选项走 keyFormUserOptions");
  assert.match(keyForm, /keyFormOrgOptions\(permissions/, "签发表单个人/Agent 组织选项走 keyFormOrgOptions");
  assert.match(keyForm, /keyFormTeamOrgOptions\(permissions/, "签发表单团队组织选项走 keyFormTeamOrgOptions");
  assert.doesNotMatch(keyForm, /enabledOrgs\.map\(/, "不得直接渲染全量启用组织（Agent 需用 scopedEnabledOrgs 同口径）");
  assert.match(keyForm, /grantType === "personal" \|\| grantType === "team_member"/, "用户字段只在个人/团队成员形态渲染");
  assert.match(keyForm, /grantType === "agent" \?/, "Agent 字段只在 Agent 形态渲染");
});

test("AC-3 Q6④ 密钥列表行/批量吊销/详情 canManageKey 用 organization_id || org_id 回退，项目详情不回退", () => {
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(
    keysPage,
    /canManageKey\(permissions,\s*k\.organization_id\s*\|\|\s*k\.org_id,\s*k\.team_id\)/,
    "密钥列表行按 organization_id || org_id 回退后判定"
  );
  assert.match(
    keysPage,
    /canManageKey\(permissions,\s*row\.organization_id\s*\|\|\s*row\.org_id,\s*row\.team_id\)/,
    "批量吊销筛选按 organization_id || org_id 回退后判定"
  );

  const keyDetail = readSource("pages/KeyDetail.tsx");
  assert.match(
    keyDetail,
    /const canWrite = can\("key\.write"\)\s*&&\s*canManageKey\(permissions,\s*key\.organization_id\s*\|\|\s*key\.org_id,\s*key\.team_id\)/,
    "密钥详情写入口按 organization_id || org_id 回退后判定"
  );

  // ProjectDetail 的组织来自团队关联，无需且不得回退 org_id
  const projectDetail = readSource("pages/ProjectDetail.tsx");
  assert.match(
    projectDetail,
    /const canKeyWrite = can\("key\.write"\)\s*&&\s*canManageKey\(permissions,\s*project\.organization_id,\s*project\.team_id\)/,
    "项目详情签发项目密钥仍按 project.organization_id 判定"
  );
  assert.doesNotMatch(projectDetail, /project\.organization_id\s*\|\|\s*project\.org_id/, "ProjectDetail 不回退 org_id");

  // 纯函数语义对照：团队密钥未显式填组织时列表只返回 org_id，回退后组织管理员可管理
  const { canManageKey } = permissionsModule;
  const orgAdmin = T("org_admin", { adminOrgIds: ["org-a"], managedTeamIds: [] });
  const row = { organization_id: null, org_id: "org-a", team_id: "tm-a" };
  assert.equal(canManageKey(orgAdmin, row.organization_id || row.org_id, row.team_id), true, "回退到 org_id 后本组织团队密钥可管理");
  assert.equal(canManageKey(orgAdmin, row.organization_id, row.team_id), false, "未回退时组织管理员看不到团队归属组织");
});

test("AC-1 AC-2 AC-3 负向角色入口不可见且允许集合为空时不打开/不产出 op（Q6 补充）", () => {
  const { canIssueKeys, keyFormGrantTypes, resolveKeyFormGrantType, keyFormUserOptions, keyFormOrgOptions, keyFormTeamOptions } =
    permissionsModule;
  const negatives = [
    T("org_admin", { adminOrgIds: [], managedTeamIds: [] }),
    T("org_admin", { adminOrgIds: [], managedTeamIds: [], actions: [] }),
    T("org_member", { managedTeamIds: [] }),
    T("internal_member", { managedTeamIds: [], actions: ["identity.read", "key.read"] }),
    T("ops"),
    T("cost_admin"),
    T("internal_readonly"),
    T(null, { actions: [] }),
  ];
  for (const perms of negatives) {
    const label = `${perms.role}/${JSON.stringify(perms.actions)}`;
    assert.equal(canIssueKeys(perms), false, `${label}: 顶部签发入口不显示`);
    assert.deepEqual(keyFormGrantTypes(perms), [], `${label}: 无允许归属类型`);
    assert.equal(resolveKeyFormGrantType(perms, "personal"), null, `${label}: 不打开表单/不产出 op`);
    assert.deepEqual(keyFormTeamOptions(perms, TEAMS), [], `${label}: 无团队选项`);
    assert.deepEqual(keyFormUserOptions(perms, "personal", USERS, TEAMS, ORGS), [], `${label}: 无个人用户选项`);
    assert.deepEqual(keyFormOrgOptions(perms, ORGS), [], `${label}: 无组织选项`);
  }

  // 页面入口门控：顶部签发与项目详情签发入口仍按能力/范围显隐，无写权限不渲染提交入口
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canWrite = can\("key\.write"\) && canIssueKeys\(permissions\)/, "Keys 顶部签发按能力与范围门控");
  assert.match(keysPage, /\{canWrite \? \(/, "签发入口受 canWrite 门控");
  assert.match(keysPage, /\{canWrite \? \([\s\S]{0,720}?签发 Key/, "签发 Key 入口位于 canWrite 分支内");
  const projectDetail = readSource("pages/ProjectDetail.tsx");
  assert.match(projectDetail, /\{canKeyWrite && project\.team_id \? \(/, "项目详情签发项目密钥入口受 canKeyWrite 门控");
  const keyForm = readSource("components/app/KeyFormSheet.tsx");
  assert.doesNotMatch(keyForm, /grantType:\s*initialGrantType\s*\?\?\s*"personal"/, "空集合或范围外类型不得静默落 personal");
});
