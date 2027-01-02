import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #521：用户团队归属按可见范围裁剪（前端：详情/目录派生展示与按团队编号筛选）。
// 测试方案：docs/test/521-用户团队归属按可见范围裁剪.md
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const identity = await import("../../src/lib/identity.ts");

function fetchUsersArgs(source) {
  const match = /fetchUsers\(\{([\s\S]*?)\}\)/.exec(source);
  assert.ok(match, "Users.tsx 需调用 fetchUsers");
  return match[1];
}

function teamFilterVar(args) {
  const mapped = /(?:^|[\s,{])team\s*:\s*([A-Za-z_$][\w$]*)/.exec(args);
  if (mapped) return mapped[1];
  if (/(?:^|[\s,{])team(?=\s*[,}])/.test(args)) return "team";
  return null;
}

test("AC-2 fetchUsers 团队筛选复用既有 team 参数且空值忽略", async () => {
  const originalFetch = globalThis.fetch;
  const urls = [];
  globalThis.fetch = async (url) => {
    urls.push(String(url));
    return new Response(JSON.stringify({ sampled_at: "2027-01-01T00:00:00Z", users: [] }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    await identity.fetchUsers({ team: "tm-sentinel-521" });
    await identity.fetchUsers({ team: "tm-a", status: "active", q: "jia" });
    await identity.fetchUsers({ team: "", q: "only-q" });
    await identity.fetchUsers({});
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.equal(urls[0], "/api/users?team=tm-sentinel-521");
  assert.equal(urls[1], "/api/users?team=tm-a&status=active&q=jia");
  assert.equal(urls[2], "/api/users?q=only-q", "空 team 不入查询串，清空后恢复可见全量");
  assert.equal(urls[3], "/api/users");
  assert.equal(identity.identityQueryString({ team: "" }), "");
});

test("AC-2 用户管理页提供按团队编号筛选输入框并把 team 传入目录接口", () => {
  const users = readSource("pages/Users.tsx");
  assert.match(
    users,
    /<(?:Input|input)\b[\s\S]{0,400}?(?:placeholder|aria-label)="[^"]*团队[^"]*(?:编号|ID)[^"]*"/,
    "Users.tsx 需提供按团队编号筛选的只读输入框（placeholder/aria-label 含「团队」与「编号」）",
  );
  const args = fetchUsersArgs(users);
  const teamVar = teamFilterVar(args);
  assert.ok(teamVar, "Users.tsx 的 fetchUsers 调用需传入 team 筛选参数");
  const stateMatch = new RegExp(
    `const\\s*\\[\\s*${teamVar}\\s*,\\s*(set\\w+)\\s*\\]\\s*=\\s*useState`,
  ).exec(users);
  assert.ok(stateMatch, `team 筛选状态 ${teamVar} 需由 useState 管理`);
  const setter = stateMatch[1];
  const valueMatch = new RegExp(`value=\\{\\s*${teamVar}(?:\\.trim\\(\\))?\\s*\\}`).exec(users);
  assert.ok(valueMatch, "团队编号输入框需绑定受控状态 value");
  const window = users.slice(Math.max(0, valueMatch.index - 200), valueMatch.index + 320);
  assert.match(window, new RegExp(`${setter}\\(`), "团队编号输入框变更需更新筛选状态");
  const loadDeps = /useCallback\([\s\S]{0,1200}?\},\s*\[([^\]]*)\]\)\s*;/.exec(users);
  assert.ok(loadDeps, "Users.tsx 需保留 useCallback 加载函数与依赖数组");
  const deps = loadDeps[1].split(",").map((item) => item.trim());
  assert.ok(deps.includes(teamVar), `加载依赖数组需包含 ${teamVar}，输入团队编号后重新拉取`);
});

test("AC-1 用户详情团队数、团队清单与团队链接由接口 teams 派生", () => {
  const detail = readSource("pages/UserDetail.tsx");
  assert.match(
    detail,
    /label="团队数"\s+value=\{String\(data\.teams\.length\)\}/,
    "团队数必须等于接口返回的 teams 条数（不通过数量泄露范围外团队）",
  );
  assert.match(detail, /data\.teams\.map\(\(team\) =>/, "组织与团队区团队清单由 data.teams 逐行渲染");
  assert.match(
    detail,
    /to=\{`\/teams\/\$\{encodeURIComponent\(team\.team_id\)\}`\}/,
    "团队链接指向 /teams/:team_id 且只来自可见 teams",
  );
  assert.match(detail, /\{team\.team_name \?\? team\.team_id\}/, "团队名称空值回落团队编号");
  assert.match(
    detail,
    /data\.organizations\.length === 0 && data\.teams\.length === 0/,
    "无组织且无可见团队时展示空态",
  );
  assert.ok(detail.includes("未加入任何组织或团队"), "空态文案保持不变");
  assert.equal(/team_ids/.test(detail), false, "用户详情不直接使用 user.team_ids 另算团队清单或数量");
  assert.equal(/data\.teams\.filter\(/.test(detail), false, "前端不另做团队可见性裁剪，只按接口返回派生");
});

test("AC-1 用户详情团队行写入口与配额卡团队项由裁剪后 teams 派生", () => {
  const detail = readSource("pages/UserDetail.tsx");
  const mapStart = detail.indexOf("data.teams.map(");
  assert.ok(mapStart >= 0, "需按 data.teams 渲染团队");
  const teamsBlock = detail.slice(mapStart);
  assert.match(
    teamsBlock,
    /canWriteTeamMember \? \(\s*<>[\s\S]{0,560}?改角色[\s\S]{0,320}?移除/,
    "团队行改角色/移除入口只在 data.teams 可见行内渲染，并受既有写权限门控",
  );

  const quotaStart = detail.indexOf("<EntityQuotaCard");
  assert.ok(quotaStart >= 0, "用户详情保留配额卡");
  const quotaEnd = detail.indexOf("/>", quotaStart);
  assert.ok(quotaEnd > quotaStart, "配额卡 JSX 需完整闭合");
  const quotaBlock = detail.slice(quotaStart, quotaEnd);
  assert.match(quotaBlock, /scopes=\{\[/, "配额卡作用域列表由 scopes 派生");
  assert.match(
    quotaBlock,
    /\.\.\.data\.teams\.map\(\(team\) => \(\{\s*kind: "team_member"(?: as const)?,\s*id: team\.team_id \+ ":" \+ user\.id,\s*label: \(team\.team_name \|\| team\.team_id\) \+ " · " \+ userDisplayName\(user\),\s*\}\)\),?/,
    "配额卡团队成员作用域项必须逐项来自 data.teams（含团队名称/编号与空值回落）",
  );
  assert.match(
    quotaBlock,
    /\{ kind: "user", id: user\.id, label: userDisplayName\(user\) \}/,
    "配额卡保留用户自身作用域",
  );
  assert.equal(/team_ids/.test(quotaBlock), false, "配额卡不得改用 team_ids 生成团队项");
});

test("AC-2 用户目录团队列直接展示接口 team_ids 不另裁剪", () => {
  const users = readSource("pages/Users.tsx");
  assert.match(
    users,
    /user\.team_ids\.length > 0 \? user\.team_ids\.join\("、"\) : "—"/,
    "用户目录团队列直接拼接接口 team_ids，空值显示「—」",
  );
  assert.equal(/team_ids\.filter\(/.test(users), false, "用户目录不另做 team_ids 裁剪");
  assert.ok(users.includes("<TableHead>团队</TableHead>"), "用户目录保留「团队」列");
});
