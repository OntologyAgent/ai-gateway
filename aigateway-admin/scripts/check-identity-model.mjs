// 身份模型（keys v7）前端与只读接口回归：用户 / 团队 / 项目 / 组织详情与密钥新归属筛选。
// 夹具直接写身份库（临时 ID 前缀 idm-），走真实管理面接口与浏览器页面；不依赖网关请求链路。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-identity-model.mjs
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loginAdmin } from "./login-helper.mjs";
import { validateBaseEnv } from "./regression-runtime.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const KEYS_DB = path.join(LOCAL, "db", "gw-keys.db");
if (!fs.existsSync(ENV_FILE)) throw new Error("找不到 " + ENV_FILE + "：先跑 scripts/dev-init-env.sh");
const { adminBase: BASE } = validateBaseEnv();

const ORG = "idm-org";
const ORG_NAME = "身份模型回归组织";
const USER = "idm-user";
const USER_NAME = "身份模型用户";
const TEAM = "idm-team";
const TEAM_NAME = "身份模型团队";
const PROJ = "idm-proj";
const PROJ_NAME = "身份模型项目";
const KEY = "idm-key";
const KEY_SA = "idm-sa-key";

const runSql = (db, statement) => execFileSync("sqlite3", [db, statement]).toString();
const cleanFixtures = () => {
  runSql(
    KEYS_DB,
    "DELETE FROM virtual_keys WHERE id IN ('" + KEY + "','" + KEY_SA + "');" +
      "DELETE FROM team_memberships WHERE team_id='" + TEAM + "' AND user_id='" + USER + "';" +
      "DELETE FROM projects WHERE id='" + PROJ + "';" +
      "DELETE FROM teams WHERE id='" + TEAM + "';" +
      "DELETE FROM organization_memberships WHERE user_id='" + USER + "' AND organization_id='" + ORG + "';" +
      "DELETE FROM users WHERE id='" + USER + "';" +
      "DELETE FROM organizations WHERE id='" + ORG + "';"
  );
};

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const waitApi = async () => {
  for (let i = 0; i < 40; i++) {
    if (await fetch(BASE + "/api/health").then((r) => r.ok).catch(() => false)) return true;
    await sleep(300);
  }
  return false;
};

await waitApi();
cleanFixtures();
runSql(
  KEYS_DB,
  "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('" + ORG + "','t1','internal',1,'" + ORG_NAME + "');" +
    "INSERT INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status) VALUES ('" + USER + "','t1','internal','idm-user','" + USER_NAME + "','" + USER_NAME + "',1,'active');" +
    "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" + USER + "','" + ORG + "','org_admin',1);" +
    "INSERT INTO teams (id, tenant_id, organization_id, name, enabled) VALUES ('" + TEAM + "','t1','" + ORG + "','" + TEAM_NAME + "',1);" +
    "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('" + TEAM + "','" + USER + "','admin',1);" +
    "INSERT INTO projects (id, tenant_id, team_id, name, enabled) VALUES ('" + PROJ + "','t1','" + TEAM + "','" + PROJ_NAME + "',1);" +
    "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, project_id, is_service_account) VALUES ('" + KEY + "','t1','idm-hash-1',1,'" + USER + "','" + ORG + "','" + TEAM + "','" + PROJ + "',0);" +
    "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, team_id, is_service_account) VALUES ('" + KEY_SA + "','t1','idm-hash-2',1,NULL,'" + ORG + "','" + TEAM + "',1);"
);

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  const getJson = (url) => page.evaluate((u) => fetch(u).then((r) => r.json()), url);

  const users = await getJson("/api/users?org=" + ORG);
  out.userRow = users.users?.find((item) => item.id === USER);
  out.userDetail = await getJson("/api/users/" + USER);
  const teams = await getJson("/api/teams?org=" + ORG);
  out.teamRow = teams.teams?.find((item) => item.id === TEAM);
  out.teamDetail = await getJson("/api/teams/" + TEAM);
  const projects = await getJson("/api/projects?team=" + TEAM);
  out.projectRow = projects.projects?.find((item) => item.id === PROJ);
  out.projectDetail = await getJson("/api/projects/" + PROJ);
  out.orgDetail = await getJson("/api/organizations/" + ORG);
  out.keysPersonal = await getJson("/api/keys?type=team_member&user=" + USER);
  out.keysSa = await getJson("/api/keys?service_account=true&team=" + TEAM);

  await page.goto(BASE + "/users", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "用户管理" }).waitFor({ timeout: 15000 });
  await page.getByRole("link", { name: USER_NAME }).first().click();
  await page.waitForURL("**/users/" + USER, { timeout: 15000 });
  await page.getByText("密钥总数").waitFor({ timeout: 15000 });
  out.userPage = {
    metrics: await page.getByText("密钥总数").count(),
    timeline: await page.getByText("活动时间线").count(),
    keyLink: await page.getByRole("link", { name: TEAM_NAME }).count(),
  };

  await page.goto(BASE + "/teams", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "团队管理" }).waitFor({ timeout: 15000 });
  await page.getByRole("link", { name: TEAM_NAME }).first().click();
  await page.waitForURL("**/teams/" + TEAM, { timeout: 15000 });
  await page.getByText(USER_NAME).first().waitFor({ timeout: 15000 });
  out.teamPage = {
    members: await page.getByText(USER_NAME).count(),
    projects: await page.getByRole("link", { name: PROJ_NAME }).count(),
    timeline: await page.getByText("活动时间线").count(),
  };

  await page.goto(BASE + "/projects", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "项目管理" }).waitFor({ timeout: 15000 });
  await page.getByRole("link", { name: PROJ_NAME }).first().click();
  await page.waitForURL("**/projects/" + PROJ, { timeout: 15000 });
  await page.getByText(KEY).first().waitFor({ timeout: 15000 });
  out.projectPage = {
    teamLink: await page.getByRole("link", { name: TEAM_NAME }).count(),
    keys: await page.getByText(KEY).count(),
    timeline: await page.getByText("活动时间线").count(),
  };

  await page.goto(BASE + "/organizations", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "组织管理" }).waitFor({ timeout: 15000 });
  await page.getByRole("link", { name: ORG_NAME }).first().click();
  await page.waitForURL("**/organizations/" + ORG, { timeout: 15000 });
  await page.getByText(USER_NAME).first().waitFor({ timeout: 15000 });
  out.orgPage = {
    members: await page.getByText(USER_NAME).count(),
    teams: await page.getByRole("link", { name: TEAM_NAME }).count(),
    timeline: await page.getByText("活动时间线").count(),
  };

  await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "虚拟 Key" }).waitFor({ timeout: 15000 });
  await page.getByLabel("密钥类型").selectOption("service_account");
  await page.waitForTimeout(800);
  out.keysPage = {
    saShown: await page.getByText(KEY_SA).count(),
    personalHidden: await page.getByText(KEY).count(),
    filter: await page.getByLabel("密钥类型").inputValue(),
  };
} finally {
  await browser.close();
  cleanFixtures();
  out.cleaned = true;
}

const checks = {
  userListAndDetail:
    out.userRow?.display_name === USER_NAME &&
    out.userRow?.enabled_key_count === 1 &&
    out.userDetail?.user?.id === USER &&
    out.userDetail?.organizations?.[0]?.organization_id === ORG &&
    out.userDetail?.teams?.[0]?.team_id === TEAM &&
    out.userDetail?.keys?.some((item) => item.id === KEY),
  teamListAndDetail:
    out.teamRow?.member_count === 1 &&
    out.teamRow?.project_count === 1 &&
    out.teamDetail?.members?.some((item) => item.user_id === USER) &&
    out.teamDetail?.projects?.some((item) => item.id === PROJ) &&
    out.teamDetail?.keys?.some((item) => item.id === KEY),
  projectListAndDetail:
    out.projectRow?.team_id === TEAM &&
    out.projectRow?.key_count === 1 &&
    out.projectDetail?.keys?.some((item) => item.id === KEY),
  orgDetail:
    out.orgDetail?.organization?.name === ORG_NAME &&
    out.orgDetail?.members?.some((item) => item.user_id === USER) &&
    out.orgDetail?.teams?.some((item) => item.id === TEAM) &&
    out.orgDetail?.projects?.some((item) => item.id === PROJ),
  keysFilter:
    out.keysPersonal?.keys?.some((item) => item.id === KEY) &&
    out.keysPersonal?.keys?.every((item) => item.user_id === USER) &&
    out.keysSa?.keys?.some((item) => item.id === KEY_SA && item.is_service_account === true),
  userPage: out.userPage?.metrics === 1 && out.userPage?.timeline === 1 && out.userPage?.keyLink >= 1,
  teamPage: out.teamPage?.members >= 1 && out.teamPage?.projects >= 1 && out.teamPage?.timeline === 1,
  projectPage: out.projectPage?.teamLink >= 1 && out.projectPage?.keys >= 1 && out.projectPage?.timeline === 1,
  orgPage: out.orgPage?.members >= 1 && out.orgPage?.teams >= 1 && out.orgPage?.timeline === 1,
  keysPage: out.keysPage?.saShown >= 1 && out.keysPage?.personalHidden === 0 && out.keysPage?.filter === "service_account",
  fixtureCleaned: out.cleaned === true,
};
console.log(JSON.stringify({ checks, out }, null, 2));
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
