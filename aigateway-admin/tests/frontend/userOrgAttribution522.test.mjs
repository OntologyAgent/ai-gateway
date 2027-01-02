import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #522：用户详情组织归属与组织数按可见范围裁剪（页面与接口同源、写入口与空值渲染守卫）。
// 测试方案：docs/test/522-用户详情组织归属与组织数裁剪.md
// 页面不新增组织筛选控件（产品总监确认第 5 项），筛选断言走接口 org 参数；与 #521 同区的团队行断言限定组织部分。
const identity = await import("../../src/lib/identity.ts");
const permissionsModule = await import("../../src/lib/permissions.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function orgBlockOfUserDetail(source) {
  const orgStart = source.indexOf("data.organizations.map");
  assert.ok(orgStart >= 0, "UserDetail.tsx 需渲染 data.organizations");
  const teamStart = source.indexOf("data.teams", orgStart);
  assert.ok(teamStart > orgStart, "UserDetail.tsx 组织块需在 data.organizations.map 与 data.teams 之间");
  return source.slice(orgStart, teamStart);
}

const SENTINEL_USER = {
  id: "u-522-jia",
  tenant_id: "t1",
  kind: "internal",
  login_name: "jia522",
  display_name: "SENTINEL-522-JIA-DISPLAY",
  enabled: true,
  status: "active",
  org_ids: ["org-522-a", "org-522-b"],
  team_ids: [],
  key_count: 0,
  enabled_key_count: 0,
};

test("AC-1 UserDetail 组织清单、名称、角色、启停由接口 organizations 直接派生且组织数等于清单长度", () => {
  const source = readSource("pages/UserDetail.tsx");
  assert.match(
    source,
    /label="组织数"\s+value=\{String\(data\.organizations\.length\)\}/,
    "组织数必须由裁剪后的 data.organizations.length 派生，不另算或硬编码",
  );
  assert.equal(
    /(?:organization_count|org_count|org_total)/.test(source),
    false,
    "页面不得另设计数字段或占位组织数",
  );
  assert.equal(
    /data\.organizations\.(?:filter|slice|sort|splice)\s*\(/.test(source),
    false,
    "页面不得对接口返回的组织清单做前端二次裁剪",
  );
  assert.match(
    source,
    /data\.organizations\.length === 0/,
    "组织清单为空时走既有空态条件（无组织用户显示空清单与组织数 0）",
  );

  const block = orgBlockOfUserDetail(source);
  assert.match(block, /data\.organizations\.map\(\(org\)/, "组织行按 data.organizations 渲染");
  assert.match(
    block,
    /org\.organization_name\s*\?\?\s*org\.organization_id/,
    "组织名称取接口 organization_name，缺省/空值回落到组织标识",
  );
  assert.match(block, /membershipRoleText\(org\.user_role\)/, "组织行展示接口返回的组织内角色");
  assert.match(block, /org\.enabled\s*\?\s*"启用"\s*:\s*"停用"/, "组织行展示接口返回的启用状态");
  assert.equal((block.match(/改角色/g) || []).length, 1, "组织块只渲染一组改角色入口（团队行不串扰）");
  assert.equal((block.match(/移除/g) || []).length, 1, "组织块只渲染一组移除入口（团队行不串扰）");
});

test("AC-1 组织成员写入口仅平台超管或绑定组织管理员可见：组织普通成员、团队管理员、内部成员无入口", () => {
  const canManage = permissionsModule.canManageOrgMembers;
  assert.equal(typeof canManage, "function", "src/lib/permissions.ts 应导出 canManageOrgMembers");

  // #482 已确认口径：组织管理员按 adminOrgIds 逐组织判定，缺 adminOrgIds 按空集合失败关闭；
  // 顶层单参入口在存在管理组织时可用，无管理组织时不放开。
  const cases = [
    [{ role: "platform_admin", actions: ["team.write"], scope: null }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org" }, false],
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: ["org-522-a"] }, true],
    [{ role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: [] }, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org" }, false],
    [{ role: "org_member", actions: ["team.write"], scope: "org", accountId: "acct-522-team-admin" }, false],
    [{ role: "internal_member", actions: ["team.write"], scope: "org" }, false],
    [{ role: "internal_readonly", actions: ["team.write"], scope: null }, false],
    [{ role: "ops", actions: ["team.write"], scope: null }, false],
    [{ role: "cost_admin", actions: ["team.write"], scope: null }, false],
    [{ role: "platform_admin", actions: [], scope: null }, false],
    [{ role: "org_admin", actions: [], scope: "org" }, false],
    [{ role: "org_admin", actions: [], scope: "org", adminOrgIds: ["org-522-a"] }, false],
    [{ role: null, actions: ["team.write"], scope: null }, false],
  ];
  for (const [permissions, expected] of cases) {
    assert.equal(canManage(permissions), expected, JSON.stringify(permissions));
  }

  // 逐组织判定对照：仅 adminOrgIds 内组织行可写，范围外行与缺 adminOrgIds 同样失败关闭。
  const orgAdminA = { role: "org_admin", actions: ["team.write"], scope: "org", adminOrgIds: ["org-522-a"] };
  assert.equal(canManage(orgAdminA, "org-522-a"), true, "管理范围内组织行可写");
  assert.equal(canManage(orgAdminA, "org-522-b"), false, "管理范围外组织行不可写");
  assert.equal(canManage(orgAdminA, undefined), true, "存在管理组织时顶层加入组织入口可用");
  assert.equal(canManage({ role: "org_admin", actions: ["team.write"], scope: "org" }, "org-522-a"), false, "缺 adminOrgIds 按行同样失败关闭");
  assert.equal(canManage({ role: "platform_admin", actions: ["team.write"], scope: null }, "org-522-any"), true, "平台超管任意组织行可写");

  const source = readSource("pages/UserDetail.tsx");
  assert.match(
    source,
    /import\s*\{[^}]*canManageOrgMembers[^}]*\}\s*from\s*"@\/lib\/permissions"/,
    "用户详情从 permissions.ts 引入共用组织成员写入口判定",
  );
  assert.match(
    source,
    /const canWriteOrgMember\s*=\s*canManageOrgMembers\(permissions\)/,
    "用户详情组织成员写入口用 canManageOrgMembers 判定",
  );
  assert.match(
    source,
    /canWriteOrgMember \? <Button[\s\S]{0,160}?加入组织/,
    "加入组织入口受组织成员写入口判定控制",
  );
  const block = orgBlockOfUserDetail(source);
  assert.match(
    block,
    /canManageOrgMembers\(permissions,\s*org\.organization_id\) \? \(\s*<>[\s\S]{0,400}?改角色[\s\S]{0,220}?移除[\s\S]{0,80}?\)\s*:\s*null/,
    "可见组织行的改角色与移除入口必须按行调用 canManageOrgMembers(permissions, org.organization_id) 判定，范围外行不返回因此入口随行消失",
  );
  assert.equal(
    /canWriteOrgMember \? \(\s*<>[\s\S]{0,400}?改角色/.test(block),
    false,
    "组织行入口不得退回顶层 canWriteOrgMember 单参门控",
  );
});

test("AC-2 用户目录组织列直接渲染接口 org_ids，不新增组织筛选控件、不做前端二次裁剪", async () => {
  const usersSource = readSource("pages/Users.tsx");
  assert.match(
    usersSource,
    /user\.org_ids\.length > 0 \? user\.org_ids\.join\("、"\) : "—"/,
    "用户目录组织列直接渲染接口返回的 org_ids",
  );
  assert.equal(
    /org_ids\s*\.\s*(?:filter|slice|map|sort)\s*\(/.test(usersSource),
    false,
    "用户目录不得对 org_ids 做前端二次裁剪",
  );
  assert.equal(
    /fetchUsers\(\{[^}]*\borg\b/.test(usersSource),
    false,
    "用户管理页不新增组织筛选控件（产品总监确认第 5 项），按组织筛选走接口 org 参数",
  );
  assert.equal(
    /const \[org|setOrg|按组织筛选/.test(usersSource),
    false,
    "用户管理页不应出现组织筛选状态/控件",
  );
  assert.match(
    usersSource,
    /fetchUsers\(\{\s*q:\s*q\.trim\(\),\s*(?:status(?:\s*,\s*team:\s*team\.trim\(\))?|team:\s*team\.trim\(\),\s*status)\s*\}\)/,
    "用户目录按关键词与状态拉取列表（兼容 #521 团队编号筛选 team 参数，可选且不引入 org 筛选），组织列跟随接口返回",
  );

  // 数据层直接透传接口 org 参数与响应，不做前端二次裁剪
  assert.equal(identity.identityQueryString({ org: "" }), "", "空 org 串忽略");
  assert.equal(identity.identityQueryString({ org: "org-522-a" }), "?org=org-522-a");
  assert.equal(identity.identityQueryString({ q: "jia", org: "" }), "?q=jia", "空 org 串不生成查询参数");

  const originalFetch = globalThis.fetch;
  const calls = [];
  const stubFetch = (payload, status = 200) => {
    globalThis.fetch = async (url) => {
      calls.push(String(url));
      return new Response(JSON.stringify(payload), {
        status,
        headers: { "content-type": "application/json" },
      });
    };
  };
  try {
    const listPayload = { sampled_at: "SENTINEL-522-SAMPLED", users: [SENTINEL_USER] };
    stubFetch(listPayload);
    const fetched = await identity.fetchUsers({ org: "org-522-b", status: "active" });
    assert.ok(calls.length === 1, "fetchUsers 应调用一次用户列表接口");
    assert.ok(calls[0].includes("/api/users?"), calls[0]);
    assert.ok(calls[0].includes("org=org-522-b"), `按组织筛选走接口 org 参数：${calls[0]}`);
    assert.ok(calls[0].includes("status=active"), calls[0]);
    assert.deepEqual(fetched, listPayload, "用户列表响应原样透传，不做前端二次裁剪");

    const detailPayload = {
      sampled_at: "SENTINEL-522-SAMPLED",
      user: SENTINEL_USER,
      organizations: [
        {
          user_id: "u-522-jia",
          organization_id: "org-522-a",
          organization_name: "SENTINEL-522-ORG-A-NAME",
          user_role: "org_member",
          enabled: true,
        },
        {
          user_id: "u-522-jia",
          organization_id: "org-522-b",
          organization_name: "SENTINEL-522-ORG-B-NAME",
          user_role: "org_admin",
          enabled: true,
        },
      ],
      teams: [],
      keys: [],
      timeline: [],
    };
    stubFetch(detailPayload);
    const detail = await identity.fetchUserDetail("u-522-jia");
    assert.ok(calls[1].includes("/api/users/u-522-jia"), calls[1]);
    assert.deepEqual(
      detail.organizations,
      detailPayload.organizations,
      "详情组织清单以接口返回为准（页面与接口同源，前端不再拆次级裁剪）",
    );
    assert.equal(detail.organizations.length, detail.user.org_ids.length, "组织数=清单长度");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-1 受限用户丙 404 与不存在用户同提示；不受限丙空清单与组织数 0", async () => {
  const source = readSource("pages/UserDetail.tsx");
  assert.match(source, /identityErrorText\(error\?\.code\)/, "用户详情 404 走共享错误码文案映射");
  assert.match(
    source,
    /if\s*\(\s*error\s*\|\|\s*!data\s*\)\s*return\s*\(\s*<TableState\s+kind="error"/,
    "详情出错时不渲染空详情或组织数据",
  );
  const errorReturn = source.indexOf('kind="error"');
  const firstOrgUse = source.indexOf("data.organizations");
  assert.ok(errorReturn >= 0 && firstOrgUse > errorReturn, "错误态先于组织清单与组织数渲染");

  const notFound = identity.identityErrorText("user_not_found");
  assert.ok(Array.isArray(notFound) && notFound.length === 2, "user_not_found 映射应为 [标题, 怎么办]");
  assert.ok(notFound[0].includes("未找到"), notFound[0]);
  assert.ok(
    notFound[1].includes("无权") || notFound[1].includes("权限") || notFound[1].includes("不可见"),
    notFound[1],
  );

  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ error: "user_not_found" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });
    const bing = await identity.fetchUserDetail("u-522-bing").catch((e) => e);
    const ghost = await identity.fetchUserDetail("u-522-ghost").catch((e) => e);
    assert.equal(bing.code, "user_not_found");
    assert.equal(ghost.code, "user_not_found");
    assert.equal(bing.message, ghost.message, "受限角色打开丙与不存在用户必须得到同一未找到提示");
    assert.equal(identity.identityErrorText(bing.code)[0], identity.identityErrorText(ghost.code)[0]);

    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          sampled_at: "SENTINEL-522-SAMPLED",
          user: { ...SENTINEL_USER, id: "u-522-bing", org_ids: [] },
          organizations: [],
          teams: [],
          keys: [],
          timeline: [],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    const empty = await identity.fetchUserDetail("u-522-bing");
    assert.deepEqual(empty.organizations, [], "不受限角色打开无组织用户丙显示空组织清单");
    assert.equal(empty.organizations.length, 0, "不受限角色打开丙组织数为 0");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-1 加入组织只列可见启用组织；个人密钥组织下拉取选中用户裁剪后的 org_ids", () => {
  const sheet = readSource("components/app/MembershipFormSheet.tsx");
  assert.match(
    sheet,
    /fetchOrganizations\(\)\.then\(\(p\) => setOrgs\(p\.organizations\.filter\(\(o\) => o\.enabled\)\)\)/,
    "加入组织下拉取 /api/organizations（既有可见范围）并只列启用组织",
  );
  assert.match(sheet, /<option value="">选一个启用中的组织<\/option>/, "加入组织只提示选择启用中的组织");
  assert.match(
    sheet,
    /const orgOptions = scopedOrgOptions\(permissions,\s*orgs\)/,
    "加入组织下拉按 #482 adminOrgIds 写范围限定可见组织（读取失败空集合失败关闭）",
  );
  assert.match(sheet, /usePermissions\(\)/, "成员表单从权限上下文取当前账号与权限");
  assert.match(
    sheet,
    /\{orgOptions\.map\(\(o\) => <option key=\{o\.id\}/,
    "组织下拉选项来自 scopedOrgOptions 过滤后的可见启用组织列表",
  );
  assert.equal(
    /\{orgs\.map\(\(o\) => <option/.test(sheet),
    false,
    "组织下拉不得绕过 scopedOrgOptions 直接渲染未限定 orgs",
  );

  const userDetail = readSource("pages/UserDetail.tsx");
  assert.match(userDetail, /fixedUserId=\{user\.id\}/, "用户详情打开加入组织表单时固定当前用户");
  assert.match(
    userDetail,
    /fixedOrgId=\{editingMember\?\.mode === "org" \? editingMember\.orgId : undefined\}/,
    "新增组织成员不固定组织，由下拉只列可见启用组织",
  );

  const keySheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(
    keySheet,
    /const userOrgOptions = \(selectedUser\?\.org_ids \?\? \[\]\)\.map\(/,
    "个人密钥组织下拉来自选中用户经接口裁剪后的 org_ids",
  );
  assert.match(
    keySheet,
    /selectedUser\.org_ids\.length === 0/,
    "选中用户没有可见组织时提示先补组织成员关系",
  );
  assert.match(
    keySheet,
    /selectedUser\.org_ids\.includes\(organizationId\)/,
    "个人密钥只能选选中用户可见的组织",
  );
});
