// M0.7 备份与恢复回归：admin backup 写多目录快照、管理面备份列表/触发与权限、admin restore 演练与恢复前备份。
// 全部用临时库与临时目录；不打印口令 / Cookie / 邀请令牌明文。用法：npm run build && node scripts/check-backup.mjs
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { chromium } from "./browser-runtime.mjs";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { requestWithConfirm } from "./confirm-helper.mjs";
import { unreachableUrl } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const TMP = createTempDir("agw-backup-");
const ADMIN_DB = path.join(TMP, "admin.db");
const REG_DB = path.join(TMP, "reg.db");
const KEYS_DB = path.join(TMP, "keys.db");
const USAGE_DB = path.join(TMP, "usage.db");
const BACKUP_A = path.join(TMP, "backup-a");
const BACKUP_B = path.join(TMP, "backup-b");
const PRE_DIR = path.join(TMP, "pre");
const LOG_FILE = path.join(TMP, "admin.log");
const PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const logFd = fs.openSync(LOG_FILE, "a");
const children = [];
const secrets = [];
const sessionSecrets = [];
const P_ROOT = "root backup uat 0";
const P_OPS = "ops backup uat 1";
secrets.push(P_ROOT, P_OPS);

const sql = (db, statement) => execFileSync("sqlite3", [db, statement]).toString();
function setupDbs() {
  sql(REG_DB, "CREATE TABLE providers (id TEXT PRIMARY KEY, value TEXT NOT NULL); INSERT INTO providers VALUES ('deepseek','reg-1');");
  sql(KEYS_DB, "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, value TEXT NOT NULL); INSERT INTO virtual_keys VALUES ('vk-1','keys-1');");
  sql(USAGE_DB, "CREATE TABLE usage_daily (day TEXT PRIMARY KEY, value TEXT NOT NULL); INSERT INTO usage_daily VALUES ('2026-12-15','usage-1');");
}

function startServer() {
  const child = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(PORT)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: unreachableUrl(),
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: REG_DB,
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
      GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
      GATEWAY_BACKUP_DIRS: BACKUP_A + path.delimiter + BACKUP_B,
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
    },
  });
  children.push(child);
}

async function waitHealth(base) {
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch(base + "/api/health");
      if (r.ok && (await r.json()).admin_db_ready === true) return;
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来：" + base);
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

function bootstrap(args, input) {
  const res = spawnSync(path.join(ROOT, ".venv/bin/python"), ["-m", "server.bootstrap_admin", ...args], {
    cwd: ROOT, encoding: "utf8", input,
  });
  if (res.status !== 0) throw new Error("bootstrap_admin 失败：" + (res.stderr || "").trim());
  return JSON.parse(res.stdout.trim());
}

class Client {
  constructor() { this.cookie = ""; }
  async req(method, p, body, extraHeaders = {}) {
    const headers = { Accept: "application/json", ...extraHeaders };
    if (this.cookie) headers.Cookie = this.cookie;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const res = await fetch(BASE + p, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    const setCookies = typeof res.headers.getSetCookie === "function" ? res.headers.getSetCookie() : [res.headers.get("set-cookie")].filter(Boolean);
    for (const h of setCookies) {
      const m = /agw_session=([^;]*)/.exec(h);
      if (m) {
        this.cookie = m[1] ? "agw_session=" + m[1] : "";
        if (m[1] && !sessionSecrets.includes(m[1])) sessionSecrets.push(m[1]);
      }
    }
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch {}
    return { status: res.status, json, text };
  }
}

async function login(client, username, password) {
  const r = await client.req("POST", "/api/auth/login", { username, password });
  assert(r.status === 200, "登录失败：" + username);
  return r;
}

async function createAccount(admin, loginName, role) {
  const body = { login_name: loginName, kind: "internal", display_name: loginName, role };
  const r = await requestWithConfirm(admin, "account_create", loginName, body, "/api/auth/accounts", body);
  assert(r.status === 200, "创建账号失败：" + loginName);
  secrets.push(r.json.invite.token);
  return r.json.invite.token;
}

async function activate(token, password) {
  const c = new Client();
  const r = await c.req("POST", "/api/auth/invite/accept", { token, password });
  assert(r.status === 200 && r.json.activated === true, "激活失败");
}

function runCli(args) {
  const out = spawnSync(BIN, args, { encoding: "utf8" });
  let json = null;
  try { json = JSON.parse(out.stdout.trim()); } catch {}
  return { code: out.status ?? -1, json, stderr: out.stderr ?? "" };
}

let browser;
try {
  setupDbs();
  startServer();
  await waitHealth(BASE);
  bootstrap(["--db", ADMIN_DB, "--login-name", "root", "--display-name", "平台超管", "--password-stdin"], P_ROOT + "\n");
  const admin = new Client();
  const rootLogin = await login(admin, "root", P_ROOT);
  assert(rootLogin.json.permissions.actions.includes("ops.run"), "平台超管应有 ops.run");
  const opsToken = await createAccount(admin, "backup-ops", "ops");
  await activate(opsToken, P_OPS);
  const ops = new Client();
  await login(ops, "backup-ops", P_OPS);

  // 1. 初始列表：目录还没建，没有备份
  let r = await admin.req("GET", "/api/system/backups");
  assert(r.status === 200, "GET backups 应 200");
  assert(r.json.dirs.length === 2 && r.json.dirs.every((d) => d.exists === false), "初始备份目录应不存在");
  assert(r.json.bundles.length === 0, "初始没有备份");

  // 2. 权限：ops 角色没有 ops.run（矩阵口径），只读角色可看列表
  r = await ops.req("POST", "/api/system/backups");
  assert(r.status === 403 && r.json.action === "ops.run", "ops 角色不能触发备份");
  r = await ops.req("GET", "/api/system/backups");
  assert(r.status === 200, "ops 角色可读备份列表");

  // 3. 平台超管触发备份：两个目录各得一份，四个库都在清单里
  r = await requestWithConfirm(admin, "backup", "backups", {}, "/api/system/backups");
  assert(r.status === 200 && r.json.ok === true, "平台超管触发备份应成功：" + r.text.slice(0, 200));
  const bundle = r.json.report.bundle;
  assert(typeof bundle === "string" && bundle.startsWith("backup-"), "返回备份目录名");
  assert(r.json.report.stores.length === 4, "清单含登记/身份/用量/管理四个库");
  for (const root of [BACKUP_A, BACKUP_B]) {
    const dir = path.join(root, bundle);
    assert(fs.existsSync(path.join(dir, "manifest.json")), "两个备份目录都应写 manifest");
    for (const file of ["registry.sqlite", "keys.sqlite", "usage.sqlite", "admin.sqlite"]) {
      assert(fs.statSync(path.join(dir, file)).size > 0, "备份快照存在：" + file);
    }
  }

  r = await admin.req("GET", "/api/system/backups");
  assert(r.status === 200 && r.json.bundles.length === 1, "列表应见一份备份");
  const listed = r.json.bundles[0];
  assert(listed.name === bundle && listed.valid === true && listed.locations.length === 2, "列表合并两个位置且校验通过");
  assert(listed.stores.length === 4 && listed.total_bytes > 0, "列表带四个库与大小");

  // 4. 恢复演练：先改坏目标库，--plan 不写，正式恢复回到备份内容且自动留下 pre-restore 备份
  const targetDir = path.join(TMP, "restore");
  fs.mkdirSync(targetDir, { recursive: true });
  const targetReg = path.join(targetDir, "reg.db");
  fs.copyFileSync(REG_DB, targetReg);
  sql(targetReg, "UPDATE providers SET value='changed' WHERE id='deepseek';");
  const before = fs.readFileSync(targetReg);
  let cli = runCli(["admin", "restore", "--from", path.join(BACKUP_A, bundle), "--registry", targetReg, "--plan"]);
  assert(cli.code === 0 && cli.json?.ok === true && cli.json?.mode === "plan", "restore --plan 应成功");
  assert(fs.readFileSync(targetReg).equals(before), "restore --plan 不应改目标文件");
  cli = runCli(["admin", "restore", "--from", path.join(BACKUP_A, bundle), "--registry", targetReg, "--backup-dir", PRE_DIR]);
  assert(cli.code === 0 && cli.json?.ok === true, "restore 应成功：" + (cli.stderr || JSON.stringify(cli.json)));
  const restoredValue = execFileSync("sqlite3", [targetReg, "SELECT value FROM providers WHERE id='deepseek';"]).toString().trim();
  assert(restoredValue === "reg-1", "恢复后回到备份内容：" + restoredValue);
  const preBundles = fs.readdirSync(PRE_DIR).filter((n) => n.startsWith("pre-restore-"));
  assert(preBundles.length === 1, "恢复前自动生成 pre-restore 备份");
  const preValue = execFileSync("sqlite3", [path.join(PRE_DIR, preBundles[0], "registry.sqlite"), "SELECT value FROM providers WHERE id='deepseek';"]).toString().trim();
  assert(preValue === "changed", "pre-restore 备份保存恢复前内容");

  // 5. 页面：系统信息页有数据库备份卡，超管能看到立即备份按钮
  browser = await chromium.launch({ channel: "chrome" });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  await page.goto(BASE + "/system", { waitUntil: "networkidle" });
  await page.locator("#username").fill("root");
  await page.locator("#password").fill(P_ROOT);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.getByRole("heading", { name: "数据库备份", exact: true }).waitFor({ timeout: 15000 });
  await page.getByText(bundle).first().waitFor({ timeout: 15000 });
  const cardText = await page.evaluate(() => document.body.innerText);
  assert(cardText.includes("数据库备份") && cardText.includes(bundle) && cardText.includes("立即备份"), "系统页备份卡片");
  await ctx.close();
} finally {
  if (browser) await browser.close();
  for (const child of children) child.kill("SIGTERM");
  let logText = "";
  try { logText = fs.readFileSync(LOG_FILE, "utf8"); } catch {}
  for (const secret of [...secrets, ...sessionSecrets]) assert(!logText.includes(secret), "服务日志出现明文敏感值");
  execFileSync("rm", ["-rf", TMP]);
}
console.log(JSON.stringify({ ok: true, checks: ["list", "permissions", "backup_two_dirs", "manifest", "restore_plan", "restore_roundtrip_pre_backup", "ui_system_backups", "zero_leak"], port: PORT }));
