import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #483：团队目录按成员筛选与成员花费余量（前端纯函数、查询串与源码接线断言）。
// 测试方案：docs/test/483-团队目录按成员筛选与成员花费余量.md；设计：docs/design/483-团队目录按成员筛选与预算余量.md。
const identity = await import("../../src/lib/identity.ts");
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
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

function jsonResponse(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

test("AC-1 团队目录成员筛选查询串：member 透传、组合条件与清空不带参数", async () => {
  assert.equal(typeof identity.fetchTeams, "function", "lib/identity.ts 需导出 fetchTeams");
  assert.equal(typeof identity.fetchTeamDetail, "function", "lib/identity.ts 需导出 fetchTeamDetail");
  const requested = [];
  await withFetch(
    async (url) => {
      requested.push(String(url));
      return jsonResponse(200, { sampled_at: "", teams: [] });
    },
    async () => {
      await identity.fetchTeams({ member: "u-alice" });
      await identity.fetchTeams({ member: "u-alice", org: "org-a", q: "A1" });
      await identity.fetchTeams({ member: "", org: "", q: "" });
      await identity.fetchTeams({});
    },
  );
  assert.equal(requested.length, 4, "四次 fetchTeams 调用都应发出请求");
  const memberOnly = new URL(requested[0], "http://example.test");
  assert.equal(memberOnly.pathname, "/api/teams");
  assert.equal(memberOnly.searchParams.get("member"), "u-alice", "按成员编号筛选需把 member 传给 /api/teams");

  const combined = new URL(requested[1], "http://example.test");
  assert.equal(combined.searchParams.get("member"), "u-alice");
  assert.equal(combined.searchParams.get("org"), "org-a");
  assert.equal(combined.searchParams.get("q"), "A1");

  for (const url of requested.slice(2)) {
    const parsed = new URL(url, "http://example.test");
    assert.equal(parsed.pathname, "/api/teams");
    assert.equal(parsed.search, "", "清空筛选（空字符串或未传）不得带任何参数，恢复可见范围全量");
  }
});

test("AC-1 团队目录页面按成员编号筛选接线、可读组织名回落与空错态优先", () => {
  const teams = readSource("pages/Teams.tsx");
  assert.match(teams, /按成员编号/, "团队目录需新增「按成员编号筛选」输入框");
  const fetchStart = teams.indexOf("fetchTeams(");
  assert.ok(fetchStart >= 0, "团队目录需通过 fetchTeams 查询团队");
  const fetchCall = teams.slice(fetchStart, fetchStart + 260);
  assert.match(fetchCall, /member/, "fetchTeams 调用需传入 member 筛选参数");
  const memberState = /const\s+\[(\w*[Mm]ember\w*),\s*set\w+\]\s*=\s*useState(?:\s*<[^>]+>)?\(""\)/.exec(teams);
  assert.ok(memberState, "团队目录需有按成员编号筛选的受控状态（初始空串，清空恢复全量）");
  assert.match(fetchCall, new RegExp(`\\b${memberState[1]}\\b`), "成员筛选状态需接入 fetchTeams 调用");
  assert.ok(
    new RegExp(`value=\\{[^}]*\\b${memberState[1]}\\b`).test(teams),
    "按成员编号筛选输入框需绑定受控状态",
  );
  assert.ok((teams.match(new RegExp(`\\b${memberState[1]}\\b`, "g")) || []).length >= 3, "成员筛选状态需用于输入、清空与查询");

  assert.match(teams, /team\.organization_name/, "所属组织列需展示可读组织名 organization_name");
  const orgCell = teams.indexOf("team.organization_name");
  const orgSnippet = teams.slice(orgCell, orgCell + 260);
  assert.match(orgSnippet, /organization_id/, "组织名称为空或旧库缺列时回落组织编号");
  assert.match(orgSnippet, /独立团队/, "无组织团队显示「独立团队」");

  for (const column of ["member_count", "project_count", "key_count"]) {
    assert.ok(teams.includes(`team.${column}`), `团队目录需展示 ${column} 列`);
  }
  assert.ok(/StatusBadge/.test(teams), "团队目录需展示状态");

  const errorIndex = teams.indexOf('kind="error"');
  const emptyIndex = teams.indexOf('kind="empty"');
  const tableIndex = teams.indexOf("<Table>");
  assert.ok(errorIndex >= 0, "团队目录错误态需走 TableState error");
  assert.ok(emptyIndex >= 0, "团队目录无匹配需走 TableState empty 空态");
  assert.ok(errorIndex < emptyIndex && emptyIndex < tableIndex, "错误态与空态必须先于列表渲染，不渲染空列表");
  assert.match(teams, /identityErrorText/, "团队目录错误态需调用共享错误文案映射");
  assert.match(teams, /identityErrorText\([^)]*code/i, "团队目录需按错误 code 映射可读中文");
});

test("AC-2 团队详情成员花费与预算余量展示、空态文案与三处同口径接线", () => {
  const identitySource = readSource("lib/identity.ts");
  const teamType = identitySource.slice(
    identitySource.indexOf("export type IdentityTeam"),
    identitySource.indexOf("};", identitySource.indexOf("export type IdentityTeam")) + 2,
  );
  assert.match(teamType, /organization_name/, "IdentityTeam 类型需含 organization_name");
  const detailType = identitySource.slice(
    identitySource.indexOf("export type TeamDetailPayload"),
    identitySource.indexOf("};", identitySource.indexOf("export type TeamDetailPayload")) + 2,
  );
  for (const field of [
    "spend_micros",
    "spend_period",
    "spend_state",
    "unpriced_tokens",
    "budget_state",
    "budget",
  ]) {
    assert.ok(detailType.includes(field), `TeamDetailPayload 成员类型需含 ${field}`);
  }

  const detail = readSource("pages/TeamDetail.tsx");
  for (const field of [
    "spend_micros",
    "spend_period",
    "spend_state",
    "unpriced_tokens",
    "budget_state",
    "budget",
    "remaining",
    "over_by",
  ]) {
    assert.ok(detail.includes(field), `团队详情成员行需展示/读取 ${field}`);
  }
  for (const text of ["未配置预算", "花费暂时无法计算", "预算暂时无法读取", "暂时无法计算", "未计价"]) {
    assert.ok(detail.includes(text), `团队详情需包含空态/不可计算文案「${text}」`);
  }
  assert.match(detail, /formatMicrosAmount/, "成员花费与上限复用既有美元金额格式化 formatMicrosAmount");
  assert.match(detail, /quotaLimitText/, "成员预算上限复用既有配额上限文案口径 quotaLimitText");
  assert.match(detail, /membershipRoleText\(member\.role\)/, "成员行保留角色文案");
  assert.ok(detail.includes("member.enabled"), "成员行保留启用状态");

  // 用户详情成员预算卡继续读同一 /api/quotas 的 team_member 策略（三处对照的数据源一侧）。
  const userDetail = readSource("pages/UserDetail.tsx");
  assert.ok(userDetail.includes("EntityQuotaCard"), "用户详情保留成员预算卡");
  assert.match(userDetail, /kind:\s*"team_member"/, "用户详情成员预算卡按 team_member 作用域取同一策略");
});

test("AC-3 团队错误文案映射、统一未找到、指标按清单长度与无凭据字段", async () => {
  const mapped = identity.identityErrorText("team_not_found");
  assert.ok(Array.isArray(mapped), "identity.ts 需为 team_not_found 提供可读错误文案映射");
  assert.match(String(mapped[0]), /未找到/, "team_not_found 标题需中文说明未找到团队");
  assert.ok(String(mapped[1]).trim().length > 0, "team_not_found 需给出提示文案");

  await withFetch(
    async () => jsonResponse(404, { error: "team_not_found" }),
    async () => {
      await assert.rejects(
        identity.fetchTeamDetail("tm-ghost"),
        (error) => {
          assert.equal(error.code, "team_not_found");
          assert.ok(identity.identityErrorText(error.code), "页面可按错误 code 映射未找到文案");
          return true;
        },
      );
    },
  );

  const detail = readSource("pages/TeamDetail.tsx");
  assert.match(detail, /identityErrorText/, "团队详情错误态需调用共享错误文案映射");
  assert.match(detail, /identityErrorText\([^)]*code/i, "团队详情需按错误 code 映射可读中文");
  assert.ok(
    /if\s*\(\s*error\s*\|\|\s*!data\s*\)\s*return\s*\(\s*<TableState\s+kind="error"/.test(detail),
    "团队详情出错时必须直接返回 TableState 错误态，不渲染空详情",
  );

  // 指标卡与清单条数一致，不得展示未裁剪的聚合计数。
  assert.match(detail, /String\(data\.members\.length\)/, "成员指标卡按成员清单长度");
  assert.match(detail, /String\(data\.projects\.length\)/, "项目指标卡按项目清单长度");
  assert.match(detail, /String\(data\.keys\.length\)/, "密钥指标卡按密钥清单长度");
  for (const forbidden of ["team.key_count", "team.project_count", "team.member_count"]) {
    assert.ok(!detail.includes(forbidden), `团队详情不得展示未裁剪计数 ${forbidden}`);
  }
  assert.match(detail, /team\.organization_name/, "团队详情头部/指标卡需展示可读组织名");
  const orgIndex = detail.indexOf("team.organization_name");
  const orgSnippet = detail.slice(orgIndex, orgIndex + 300);
  assert.match(orgSnippet, /organization_id/, "详情组织名回落组织编号");
  assert.match(orgSnippet, /独立/, "详情无组织显示「独立」文案");

  for (const file of ["pages/Teams.tsx", "pages/TeamDetail.tsx"]) {
    const source = readSource(file);
    assert.ok(!source.includes("key_hash"), `${file} 不得渲染密钥哈希字段`);
    assert.ok(!source.includes("key_prefix"), `${file} 不得渲染密钥前缀/明文`);
  }
});

test("AC-3 可见行内跨范围归属标识展示口径：密钥项目为空显示占位「—」、不渲染范围外归属与预算标识", () => {
  // 设计补充（COO 2027-01-02 新规）：受限角色可见行不展示可见范围外的团队/项目/归属标识；
  // 页面只渲染后端已过滤/脱敏字段，密钥的项目字段为空时显示占位「—」，不展示隐藏编号。
  // 与 #485 的边界（方案 A）：#483 要求成员预算响应不返回、页面不渲染 scope_id；
  // #485 只在「当前团队 + 当前成员」精确匹配 team_member 策略及对应配额操作/成员配额表单接线中使用 scope_id。
  // 因此 scope_id 不再做源码级全禁，而是收窄为：除下方白名单的精确匹配用法外，源码任何位置
  //（尤其 JSX/文本/成员预算摘要等渲染与输出层）出现 scope_id 或 memberScopeId 一律判失败；
  // 跨范围归属字段 key.team_id/key.default_project_id/key.subject_id 仍保持源码级禁止。
  const detail = readSource("pages/TeamDetail.tsx");
  assert.match(
    detail,
    /key\.project_id\s*\?\?\s*"—"/,
    "团队详情密钥行项目字段为空（被脱敏）时显示占位「—」，不展示隐藏编号",
  );
  assert.match(
    detail,
    /key\.user_id\s*\?\?\s*\(key\.is_service_account\s*\?\s*"服务账号"\s*:\s*"—"\)/,
    "密钥归属用户为空时显示服务账号/占位，不展示范围外归属人标识",
  );
  for (const forbidden of ["key.team_id", "key.default_project_id", "key.subject_id"]) {
    assert.ok(!detail.includes(forbidden), `团队详情不得渲染范围外归属标识 ${forbidden}`);
  }
  const allowedScopeUses = [
    /const\s+memberScopeId\s*=\s*\(userId:\s*string\)\s*=>\s*team\.id\s*\+\s*":"\s*\+\s*userId/,
    /policy\.scope_kind\s*===\s*["']team_member["']\s*&&\s*policy\.scope_id\s*===\s*memberScopeId\(userId\)/,
    /op:\s*["']quota\.remove["'],\s*scope_kind:\s*["']team_member["'],\s*scope_id:\s*memberScopeId\(userId\)/,
    /\{\s*kind:\s*["']team_member["'],\s*id:\s*memberScopeId\(quotaFormMember\.user_id\),\s*label:\s*quotaFormMember\.label\s*\}/,
    /["']team_member:["']\s*\+\s*memberScopeId\(quotaFormMember\.user_id\)/,
  ];
  let scopeResidual = detail;
  for (const allowed of allowedScopeUses) {
    scopeResidual = scopeResidual.replace(new RegExp(allowed.source, "g"), "");
  }
  for (const identifier of ["scope_id", "memberScopeId"]) {
    assert.ok(
      !scopeResidual.includes(identifier),
      `团队详情仅允许 #485 的当前团队+当前成员精确匹配使用 ${identifier}，渲染/输出层与其他位置一律禁止`,
    );
  }
  if (detail.includes("memberScopeId")) {
    assert.match(
      detail,
      /const\s+memberScopeId\s*=\s*\(userId:\s*string\)\s*=>\s*team\.id\s*\+\s*":"\s*\+\s*userId/,
      "成员预算 scope_id 只能由当前页面团队编号与当前成员用户编号组成",
    );
    assert.match(
      detail,
      /policy\.scope_kind\s*===\s*["']team_member["']\s*&&\s*policy\.scope_id\s*===\s*memberScopeId\(userId\)/,
      "成员预算只按当前页面团队 + 当前成员精确匹配 team_member 策略",
    );
  }
  // 团队目录只展示当前可见团队自身的组织归属（可读名、回落组织编号、独立团队）。
  const teams = readSource("pages/Teams.tsx");
  for (const field of ["team.organization_name", "team.organization_id"]) {
    assert.ok(teams.includes(field), `团队目录组织列只使用当前团队自身归属字段 ${field}`);
  }
});
