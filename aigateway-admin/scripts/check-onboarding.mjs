// 管理面账号入驻浏览器回归（V1.5）：真实 uvicorn + 临时管理库 / 身份库 / 登记库 + 本机 SMTP 接收端 +
// Vite 预览 + Playwright。覆盖邮件服务配置、模板预览 / 测试 / 恢复默认、自助注册（白名单外与已有账号防枚举、
// 邮件验证、默认开通）、组织 / 团队邀请生命周期（重发失效、撤销、已有账号与新账号接受）、复制链接、
// 发信失败降级与重试、开通任务失败与幂等重试、权限拒绝、审计与零明文。
// 不打印任何密码、一次性令牌、SMTP 授权码或 ADMIN_MAIL_SECRET_KEY。用法：npm run build && node scripts/check-onboarding.mjs
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import crypto from "node:crypto";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { chromium } from "./browser-runtime.mjs";
import { createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { requestWithConfirm } from "./confirm-helper.mjs";
import { unreachableUrl } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const DIST = path.join(ROOT, "dist");

function resolvePython() {
  const candidates = [
    process.env.PYTHON,
    path.join(ROOT, ".venv/bin/python"),
    "python3",
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      const probe = spawnSync(candidate, ["-c", "import fastapi, cryptography"], { encoding: "utf8" });
      if (probe.status === 0) return candidate;
    } catch {}
  }
  return process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
}

const PYTHON = resolvePython();
const TMP = createTempDir("agw-onboarding-");
const ADMIN_DB = path.join(TMP, "admin.db");
const KEYS_DB = path.join(TMP, "keys.db");
const REGISTRY_DB = path.join(TMP, "registry.db");
const USAGE_DB = path.join(TMP, "usage.db");
const LOG_FILE = path.join(TMP, "admin.log");
const WEB_LOG_FILE = path.join(TMP, "vite-preview.log");
const SMTP_LOG_FILE = path.join(TMP, "fake-smtp.log");
const MAILBOX = path.join(TMP, "mailbox.jsonl");
const FAIL_FILE = path.join(TMP, "gateway-fail.flag");
const GATEWAY_STATE_FILE = path.join(TMP, "gateway-changes.txt");
const FAKE_GATEWAY_PY = path.join(TMP, "fake-gateway.py");
const FAKE_GATEWAY = path.join(TMP, "fake-gateway");
const VITE_CONFIG = path.join(TMP, "vite.preview.config.mjs");

const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const MAIL_SECRET_KEY = "onboarding-test-mail-secret-" + crypto.randomBytes(32).toString("base64url");
// 所有不得出现在数据库、日志、审计或列表响应里的明文
const secrets = [MAIL_SECRET_KEY];

const P_ROOT = "root onboarding password 0";
const P_ORGADMIN = "org admin onboarding password 1";
const P_TEAMADMIN = "team admin onboarding password 2";
const P_VIEWER = "viewer onboarding password 3";
const P_EXT = "external onboarding password 4";
const P_ALICE = "alice onboarding password 5";
const P_BOB = "bob onboarding password 6";
const P_DAVE = "dave onboarding password 7";
const P_FAILREG = "fail registration password 8";
const P_INVFAIL = "invite fail password 9";
secrets.push(P_ROOT, P_ORGADMIN, P_TEAMADMIN, P_VIEWER, P_EXT, P_ALICE, P_BOB, P_DAVE, P_FAILREG, P_INVFAIL);

const GENERIC_REGISTER_MESSAGE = "如果该邮箱符合条件，验证邮件已发送，请查收；否则请联系外部组织管理员邀请加入。";
const children = [];
const logFds = [];
let browser;
let BASE = "";

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

function shellQuote(value) {
  return "'" + String(value).replace(/'/g, "'\"'\"'") + "'";
}

function sqlQuote(value) {
  return "'" + String(value).replace(/'/g, "''") + "'";
}

function query(db, sql) {
  const out = execFileSync("sqlite3", ["-cmd", ".timeout 5000", "-json", db, sql], { encoding: "utf8" }).trim();
  return out ? JSON.parse(out) : [];
}

function queryOne(db, sql) {
  return query(db, sql)[0] ?? null;
}

function execute(db, sql) {
  execFileSync("sqlite3", ["-cmd", ".timeout 5000", db, sql], { encoding: "utf8" });
}

async function waitUntil(fn, label, { timeoutMs = 15000, intervalMs = 100 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await fn();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await delay(intervalMs);
  }
  if (lastError) throw new Error("等待超时：" + label + "（" + lastError.message + "）");
  throw new Error("等待超时：" + label);
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const port = srv.address().port;
      srv.close(() => resolve(port));
    });
  });
}

function stopChild(child) {
  return new Promise((resolve) => {
    if (!child || child.exitCode !== null || child.signalCode !== null) {
      resolve();
      return;
    }
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(finish, 3000);
    timer.unref?.();
    child.once("exit", finish);
    try {
      child.kill("SIGTERM");
    } catch {
      finish();
    }
  });
}

const KEYS_SCHEMA = `
CREATE TABLE organizations (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT,
    cost_center TEXT, contact_name TEXT, contact_email TEXT
);
CREATE TABLE users (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, login_name TEXT,
    display_name TEXT, name TEXT, enabled INTEGER NOT NULL, status TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE organization_memberships (
    user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL,
    enabled INTEGER NOT NULL, PRIMARY KEY (user_id, organization_id)
);
CREATE TABLE teams (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT,
    team_alias TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE team_memberships (
    team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL, enabled INTEGER NOT NULL,
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT,
    name TEXT, description TEXT, enabled INTEGER NOT NULL, models TEXT
);
CREATE TABLE agents (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL,
    kill_switch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE dictionary_entries (
    kind TEXT NOT NULL, id TEXT NOT NULL, tenant_id TEXT NOT NULL,
    name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id)
);
CREATE TABLE virtual_keys (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT,
    default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT,
    allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, user_id TEXT,
    organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT,
    is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT
);
INSERT INTO organizations VALUES ('org-a','t1','internal',1,'示例组织',NULL,NULL,NULL);
INSERT INTO organizations VALUES ('org-b','t1','external',1,'外部组织',NULL,NULL,NULL);
INSERT INTO organizations VALUES ('org-off','t1','internal',0,'停用组织',NULL,NULL,NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1,NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a2','t1','org-a','团队 A2',NULL,NULL,1,NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-b','t1','org-b','团队 B',NULL,NULL,1,NULL);
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-free','t1',NULL,'独立团队',NULL,NULL,1,NULL);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1,NULL);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-b','t1','tm-b',NULL,'项目 B',NULL,1,NULL);
`;

const REGISTRY_SCHEMA = `
CREATE TABLE providers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL,
    enabled INTEGER NOT NULL, type TEXT, logo TEXT, logo_color TEXT,
    website TEXT, api_key_url TEXT, sort_order INTEGER,
    credential_mode TEXT, credential_hint TEXT, credential_fingerprint TEXT
);
CREATE TABLE endpoints (
    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL,
    native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL,
    model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL,
    model_version TEXT, context_window INTEGER, max_output_tokens INTEGER,
    input_modalities TEXT, effort_levels TEXT, effort_default TEXT
);
CREATE TABLE admin_changes (
    change_id TEXT PRIMARY KEY, ts TEXT NOT NULL, actor TEXT,
    source_ip TEXT NOT NULL DEFAULT '', reason TEXT, result TEXT NOT NULL,
    ops_json TEXT NOT NULL DEFAULT '[]', category TEXT NOT NULL DEFAULT 'config',
    scope TEXT, detail TEXT NOT NULL DEFAULT '', changes_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO providers (id, name, credential_ref, enabled, type)
    VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1, 'deepseek');
INSERT INTO endpoints VALUES
    ('ep-1','deepseek','m-one','openai_chat','m-one','https://api.deepseek.com/v1','chat',10,1,'2026-12-01',64000,8192,'["text"]','["low","high"]','high');
INSERT INTO endpoints VALUES
    ('ep-2','deepseek','m-two','anthropic_messages','m-two','https://api.deepseek.com','chat',20,1,'2026-12-01',64000,8192,'["text"]',NULL,NULL);
`;

function setupDatabases() {
  execute(ADMIN_DB, "PRAGMA journal_mode=WAL;");
  execute(ADMIN_DB, "SELECT 1;");
  execute(KEYS_DB, KEYS_SCHEMA);
  execute(REGISTRY_DB, REGISTRY_SCHEMA);
}

function writeFakeGateway() {
  const source = `#!/usr/bin/env python3
import json
import os
import sqlite3
import sys
from pathlib import Path

args = sys.argv[1:]
if len(args) < 2 or args[0] != "admin" or args[1] != "apply":
    sys.stderr.write("unsupported command\\n")
    raise SystemExit(4)
keys = ""
plan = False
index = 2
while index < len(args):
    token = args[index]
    if token == "--keys" and index + 1 < len(args):
        keys = args[index + 1]
        index += 2
    elif token == "--registry" and index + 1 < len(args):
        index += 2
    elif token == "--plan":
        plan = True
        index += 1
    else:
        index += 1
fail_file = os.environ.get("GATEWAY_FAKE_FAIL_FILE", "")
if fail_file and Path(fail_file).exists():
    sys.stderr.write("injected apply failure\\n")
    raise SystemExit(3)
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.stderr.write("invalid change document\\n")
    raise SystemExit(4)
if not keys:
    sys.stderr.write("missing keys\\n")
    raise SystemExit(4)
if not plan:
    conn = sqlite3.connect(keys)
    try:
        for op in doc.get("ops", []):
            name = op.get("op")
            if name == "org.member.upsert":
                conn.execute(
                    "INSERT INTO organization_memberships(user_id, organization_id, user_role, enabled) "
                    "VALUES(?,?,?,?) ON CONFLICT(user_id, organization_id) DO UPDATE SET "
                    "user_role=excluded.user_role, enabled=excluded.enabled",
                    (op["user_id"], op["organization_id"], op.get("user_role", "org_member"), 1 if op.get("enabled", True) else 0),
                )
            elif name == "team.member.upsert":
                conn.execute(
                    "INSERT INTO team_memberships(team_id, user_id, role, enabled) "
                    "VALUES(?,?,?,?) ON CONFLICT(team_id, user_id) DO UPDATE SET "
                    "role=excluded.role, enabled=excluded.enabled",
                    (op["team_id"], op["user_id"], op.get("role", "user"), 1 if op.get("enabled", True) else 0),
                )
            elif name == "team.upsert":
                conn.execute(
                    "UPDATE teams SET models=? WHERE id=?",
                    (json.dumps(op.get("models", []), ensure_ascii=False), op["id"]),
                )
            elif name == "project.upsert":
                conn.execute(
                    "UPDATE projects SET models=? WHERE id=?",
                    (json.dumps(op.get("models", []), ensure_ascii=False), op["id"]),
                )
        conn.commit()
    finally:
        conn.close()
change_id = str(doc.get("change_id") or "")
replayed = False
state_file = os.environ.get("GATEWAY_FAKE_STATE_FILE", "")
if state_file and change_id:
    state_path = Path(state_file)
    seen = set(state_path.read_text(encoding="utf-8").splitlines()) if state_path.exists() else set()
    if change_id in seen:
        replayed = True
    else:
        state_path.write_text("\\n".join(sorted(seen | {change_id})) + "\\n", encoding="utf-8")
report = {
    "ok": True,
    "change_id": change_id,
    "replayed": replayed,
    "changes": [{"op": op.get("op")} for op in doc.get("ops", []) if isinstance(op, dict)],
    "reload_required": False,
}
sys.stdout.write(json.dumps(report, ensure_ascii=False))
`;
  fs.writeFileSync(FAKE_GATEWAY_PY, source, { encoding: "utf8" });
  fs.writeFileSync(
    FAKE_GATEWAY,
    "#!/bin/sh\nexec " + shellQuote(PYTHON) + " " + shellQuote(FAKE_GATEWAY_PY) + " \"$@\"\n",
    { mode: 0o755 },
  );
  fs.chmodSync(FAKE_GATEWAY, 0o755);
}

function writeViteConfig(backendPort) {
  const target = "http://127.0.0.1:" + backendPort;
  const configUrl = pathToFileURL(path.join(ROOT, "vite.config.ts")).href;
  const source = [
    `import base from ${JSON.stringify(configUrl)};`,
    "export default {",
    "  ...base,",
    "  preview: {",
    "    ...(base.preview || {}),",
    "    proxy: {",
    "      ...((base.preview && base.preview.proxy) || {}),",
    `      "/api": ${JSON.stringify(target)},`,
    "    },",
    "  },",
    "};",
    "",
  ].join("\n");
  fs.writeFileSync(VITE_CONFIG, source, { encoding: "utf8" });
}

function serverEnv() {
  return {
    ...process.env,
    SESSION_IDLE_TTL_SECONDS: "",
    SESSION_MAX_TTL_SECONDS: "",
    MAX_SESSIONS_PER_ACCOUNT: "20",
    ADMIN_DB,
    ADMIN_MAIL_SECRET_KEY: MAIL_SECRET_KEY,
    ADMIN_MAIL_WORKER_DISABLED: "",
    ADMIN_COOKIE_SECURE: "0",
    ADMIN_DIST: DIST,
    GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
    GATEWAY_BASE_URL: unreachableUrl(),
    GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
    GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
    GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
    GATEWAY_BIN: FAKE_GATEWAY,
    GATEWAY_FAKE_FAIL_FILE: FAIL_FILE,
    GATEWAY_FAKE_STATE_FILE: GATEWAY_STATE_FILE,
    TRACKING_ENABLED: "0",
  };
}

function startBackend(port) {
  const logFd = fs.openSync(LOG_FILE, "a");
  logFds.push(logFd);
  const child = spawn(PYTHON, ["-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", String(port)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: serverEnv(),
  });
  children.push(child);
  return child;
}

async function waitBackend(port) {
  return waitUntil(async () => {
    try {
      const res = await fetch("http://127.0.0.1:" + port + "/api/health");
      if (!res.ok) return null;
      const body = await res.json();
      return body.admin_db_ready === true ? body : null;
    } catch {
      return null;
    }
  }, "管理面启动", { timeoutMs: 30000, intervalMs: 150 });
}

function startPreview(port) {
  const logFd = fs.openSync(WEB_LOG_FILE, "a");
  logFds.push(logFd);
  const viteBin = path.join(ROOT, "node_modules/.bin/vite");
  const child = spawn(viteBin, [
    "preview",
    "--config", VITE_CONFIG,
    "--host", "127.0.0.1",
    "--port", String(port),
    "--strictPort",
  ], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: process.env,
  });
  children.push(child);
  return child;
}

async function waitPreview() {
  return waitUntil(async () => {
    try {
      const res = await fetch(BASE + "/api/health");
      if (!res.ok) return null;
      const body = await res.json();
      return body.admin_db_ready === true ? body : null;
    } catch {
      return null;
    }
  }, "Vite 预览与后端代理启动", { timeoutMs: 30000, intervalMs: 150 });
}

function startSmtp(port = 0) {
  const portFile = path.join(TMP, "smtp-port-" + crypto.randomBytes(4).toString("hex") + ".txt");
  const logFd = fs.openSync(SMTP_LOG_FILE, "a");
  logFds.push(logFd);
  const child = spawn(PYTHON, [
    path.join(ROOT, "scripts/fake-smtp.py"),
    "--host", "127.0.0.1",
    "--port", String(port),
    "--port-file", portFile,
    "--mailbox", MAILBOX,
  ], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: process.env,
  });
  children.push(child);
  return { child, portFile };
}

async function waitSmtpPort(portFile) {
  const text = await waitUntil(() => {
    if (!fs.existsSync(portFile)) return null;
    const value = fs.readFileSync(portFile, "utf8").trim();
    return value ? value : null;
  }, "本机 SMTP 监听", { timeoutMs: 15000, intervalMs: 100 });
  return Number(text);
}

function bootstrap(args, input) {
  const res = spawnSync(PYTHON, ["-m", "server.bootstrap_admin", ...args], {
    cwd: ROOT,
    encoding: "utf8",
    input,
    env: serverEnv(),
  });
  if (res.status !== 0) throw new Error("bootstrap_admin 失败：" + (res.stderr || "").trim());
  return JSON.parse(res.stdout.trim());
}

class Client {
  constructor(base = BASE) {
    this.base = base;
    this.cookie = "";
  }
  async req(method, p, body, extraHeaders = {}) {
    const headers = { Accept: "application/json", ...extraHeaders };
    if (this.cookie) headers.Cookie = this.cookie;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const res = await fetch(this.base + p, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const setCookies = typeof res.headers.getSetCookie === "function"
      ? res.headers.getSetCookie()
      : [res.headers.get("set-cookie")].filter(Boolean);
    for (const header of setCookies) {
      const m = /agw_session=([^;]*)/.exec(header);
      if (m) this.cookie = m[1] ? "agw_session=" + m[1] : "";
    }
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch {}
    return { status: res.status, json, text, headers: res.headers };
  }
  async login(username, password) {
    const r = await this.req("POST", "/api/auth/login", { username, password });
    assert(r.status === 200, "API 登录失败：" + username + " status=" + r.status);
    return r;
  }
  async reauth(password, action, target = "") {
    const r = await this.req("POST", "/api/auth/reauth", { password, purpose: "onboarding", action, target });
    assert(r.status === 200 && r.json && r.json.reauth_token, "二次验证失败：" + action + " status=" + r.status);
    return r.json.reauth_token;
  }
}

async function apiLogin(username, password) {
  const client = new Client();
  await client.login(username, password);
  return client;
}

function readMails() {
  if (!fs.existsSync(MAILBOX)) return [];
  return fs.readFileSync(MAILBOX, "utf8")
    .split("\n")
    .filter((line) => line.trim())
    .map((line) => {
      try { return JSON.parse(line); } catch { return null; }
    })
    .filter(Boolean);
}

async function waitForMail(predicate, label, timeoutMs = 20000) {
  return waitUntil(() => readMails().find(predicate) || null, label, { timeoutMs, intervalMs: 100 });
}

function linkTokenFromText(text, route) {
  const source = String(text || "").replace(/&amp;/g, "&");
  const escaped = route.replace(/\//g, "\\/");
  const re = new RegExp("(https?://[^\\s\"'<>]+" + escaped + "#token=([A-Za-z0-9_\\-]+))");
  const match = re.exec(source);
  if (!match) return null;
  return { url: match[1], token: match[2] };
}

function mailLinkFor(record, route) {
  return linkTokenFromText(record.text, route) || linkTokenFromText(record.html, route);
}

function tokenFromLink(link) {
  const m = /#token=([^&#\s]+)/.exec(String(link || ""));
  assert(m, "链接缺少一次性令牌片段");
  return m[1];
}

async function gotoPath(page, p) {
  await page.goto(BASE + p, { waitUntil: "domcontentloaded" });
}

async function gotoLink(page, linkOrUrl) {
  const url = /^https?:\/\//.test(linkOrUrl) ? linkOrUrl : BASE + linkOrUrl;
  try {
    await page.goto(url, { waitUntil: "domcontentloaded" });
  } catch {
    throw new Error("打开一次性链接失败");
  }
}

async function uiLogin(browser, username, password) {
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    permissions: ["clipboard-read", "clipboard-write"],
  });
  const page = await ctx.newPage();
  await gotoPath(page, "/");
  await page.locator("#username").waitFor({ timeout: 15000 });
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(password);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.locator("#username").waitFor({ state: "detached", timeout: 15000 });
  return { ctx, page };
}

async function confirmReauth(page, password, confirmLabel) {
  await page.locator("#onboarding-reauth-password").waitFor({ timeout: 15000 });
  await page.locator("#onboarding-reauth-password").fill(password);
  await page.getByRole("button", { name: confirmLabel, exact: true }).click();
  await page.locator("#onboarding-reauth-password").waitFor({ state: "detached", timeout: 30000 });
}

async function openTab(page, name) {
  await page.getByRole("tab", { name, exact: true }).click();
}

function latestDeliveryForRecipient(recipient) {
  return queryOne(
    ADMIN_DB,
    "SELECT id, status, attempts, last_error, mail_type, recipient_email FROM admin_mail_deliveries " +
      "WHERE recipient_email=" + sqlQuote(recipient) + " ORDER BY rowid DESC LIMIT 1",
  );
}

async function waitDeliverySent(recipient, label, timeoutMs = 20000) {
  return waitUntil(() => {
    const row = latestDeliveryForRecipient(recipient);
    return row && row.status === "sent" ? row : null;
  }, label || ("等待投递完成：" + recipient), { timeoutMs, intervalMs: 120 });
}

async function waitInvitationRow(page, email) {
  const row = page.locator("tr[data-invitation-id]").filter({ hasText: email }).first();
  await row.waitFor({ timeout: 15000 });
  return row;
}

async function copyLinkFromDialog(page, scope) {
  const code = scope.locator("code").filter({ hasText: "/accept-invite#token=" }).first();
  await code.waitFor({ timeout: 15000 });
  const link = (await code.textContent())?.trim() || "";
  await scope.getByRole("button", { name: "复制链接", exact: true }).click();
  await scope.getByRole("button", { name: "已复制", exact: true }).waitFor({ timeout: 5000 });
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  assert(copied === link, "复制链接写入剪贴板的内容不一致");
  return link;
}

async function acceptNewInvite(page, link, password, displayName, expectedLines, options = {}) {
  await gotoLink(page, link);
  await page.getByText("接受邀请", { exact: true }).first().waitFor({ timeout: 15000 });
  await page.locator("#invite-password").waitFor({ timeout: 15000 });
  for (const line of expectedLines) {
    assert((await page.evaluate(() => document.body.innerText)).includes(line), "邀请确认页缺少：" + line);
  }
  await page.locator("#invite-password").fill(password);
  await page.locator("#invite-confirm").fill(password);
  if (displayName) await page.locator("#invite-display-name").fill(displayName);
  await page.getByRole("button", { name: "设置密码并接受邀请", exact: true }).click();
  if (options.expectEnterAdmin === false) {
    await page.locator('[data-testid="invite-done"]').waitFor({ timeout: 20000 });
    return page.locator('[data-testid="invite-done"]').innerText();
  }
  // M14.11：邀请接受签发会话后直接整页刷新进入管理面（无全局权限的外部账号落到安全设置）。
  await page.waitForURL((url) => !url.pathname.startsWith("/accept-invite"), { timeout: 20000 });
  await page.locator("h1", { hasText: "安全设置" }).waitFor({ timeout: 15000 });
  await page.locator("#current-password").waitFor({ timeout: 15000 });
  assert((await page.locator("#username").count()) === 0, "自动进入管理面后不应停留在登录页");
  return page.evaluate(() => document.body.innerText);
}

async function acceptExistingInvite(page, link) {
  await gotoLink(page, link);
  await page.getByText("接受邀请", { exact: true }).first().waitFor({ timeout: 15000 });
  await page.getByText("该邮箱已有账号，接受邀请后不会重置密码，也不会改变你的登录方式。").waitFor({ timeout: 15000 });
  assert((await page.locator("#invite-password").count()) === 0, "已有账号邀请不应要求设置密码");
  await page.getByRole("button", { name: "接受邀请", exact: true }).click();
  await page.locator('[data-testid="invite-done"]').waitFor({ timeout: 20000 });
  return page.locator('[data-testid="invite-done"]').innerText();
}

async function submitRegistration(page, email) {
  await gotoPath(page, "/register");
  await page.locator("#register-email").waitFor({ timeout: 15000 });
  await page.locator("#register-email").fill(email);
  await page.getByRole("button", { name: "提交注册申请", exact: true }).click();
  await page.locator('[data-testid="register-success"]').waitFor({ timeout: 15000 });
  return page.locator('[data-testid="register-success"]').innerText();
}

async function verifyRegistration(page, link, password, displayName, email) {
  await gotoLink(page, link);
  await page.locator("#register-verify-password").waitFor({ timeout: 15000 });
  const text = await page.evaluate(() => document.body.innerText);
  assert(text.includes(email), "验证页显示邮箱");
  await page.locator("#register-verify-password").fill(password);
  await page.locator("#register-verify-confirm").fill(password);
  if (displayName) await page.locator("#register-verify-display-name").fill(displayName);
  await page.getByRole("button", { name: "设置密码并激活", exact: true }).click();
  await page.locator('[data-testid="register-verify-done"]').waitFor({ timeout: 20000 });
  return page.locator('[data-testid="register-verify-done"]').innerText();
}

async function exhaustDeliveryAttempts(deliveryId) {
  const deadline = Date.now() + 60000;
  while (Date.now() < deadline) {
    const row = queryOne(
      ADMIN_DB,
      "SELECT id, status, attempts, next_attempt_at, last_error FROM admin_mail_deliveries WHERE id=" + sqlQuote(deliveryId),
    );
    if (!row) throw new Error("投递记录不存在");
    if (row.status === "failed") return row;
    if (row.status === "pending" && row.attempts < 5) {
      execute(
        ADMIN_DB,
        "UPDATE admin_mail_deliveries SET next_attempt_at=0 WHERE id=" + sqlQuote(deliveryId) + " AND status='pending';",
      );
    }
    await delay(120);
  }
  throw new Error("等待投递重试耗尽超时");
}

function seedIdentityUser(accountId, loginName, displayName, kind = "internal") {
  const now = new Date().toISOString().replace(/\.\d+Z$/, "Z");
  execute(
    KEYS_DB,
    "INSERT OR REPLACE INTO users (id, tenant_id, kind, login_name, display_name, name, enabled, status, created_at, updated_at) " +
      "VALUES (" + sqlQuote(accountId) + ",'t1'," + sqlQuote(kind) + "," + sqlQuote(loginName) + "," +
      sqlQuote(displayName) + "," + sqlQuote(displayName) + ",1,'active'," + sqlQuote(now) + "," + sqlQuote(now) + ");",
  );
}

async function main() {
  assert(fs.existsSync(path.join(DIST, "index.html")), "缺少前端构建产物：先执行 npm run build");
  setupDatabases();
  writeFakeGateway();

  const backendPort = await getFreePort();
  const webPort = await getFreePort();
  assert(backendPort !== webPort, "临时端口冲突");
  BASE = "http://127.0.0.1:" + webPort;
  writeViteConfig(backendPort);

  const smtp = startSmtp(0);
  const smtpPort = await waitSmtpPort(smtp.portFile);
  let smtpChild = smtp.child;

  startBackend(backendPort);
  await waitBackend(backendPort);
  startPreview(webPort);
  await waitPreview();

  // ── 0. 首个平台超管与固定夹具账号 ───────────────────────────
  const rootBoot = bootstrap(
    ["--db", ADMIN_DB, "--login-name", "root", "--display-name", "平台超管", "--password-stdin"],
    P_ROOT + "\n",
  );
  assert(rootBoot.created === true && rootBoot.account && rootBoot.account.id, "bootstrap 创建首个管理员");
  const rootApi = await apiLogin("root", P_ROOT);

  async function createAndActivate(loginName, kind, password) {
    const body = { login_name: loginName, kind, display_name: loginName };
    if (kind === "internal") body.role = "internal_readonly";
    const r = await requestWithConfirm(rootApi, "account_create", body.login_name, body, "/api/auth/accounts", body);
    assert(r.status === 200 && r.json?.account && r.json?.invite?.token, "创建账号失败：" + loginName + " status=" + r.status);
    secrets.push(r.json.invite.token);
    const c = new Client();
    const accepted = await c.req("POST", "/api/auth/invite/accept", { token: r.json.invite.token, password });
    assert(accepted.status === 200 && accepted.json?.activated === true, "激活账号失败：" + loginName);
    return { account: r.json.account };
  }

  const orgAdmin = await createAndActivate("orgadmin", "internal", P_ORGADMIN);
  const teamAdmin = await createAndActivate("teamadmin", "internal", P_TEAMADMIN);
  await createAndActivate("viewer", "internal", P_VIEWER);
  await createAndActivate("extuser", "external", P_EXT);

  execute(ADMIN_DB, "UPDATE admin_account_roles SET role='org_admin' WHERE account_id=" + sqlQuote(orgAdmin.account.id) + ";");
  execute(ADMIN_DB, "UPDATE admin_account_roles SET role='internal_member' WHERE account_id=" + sqlQuote(teamAdmin.account.id) + ";");
  seedIdentityUser(orgAdmin.account.id, "orgadmin", "组织管理员");
  seedIdentityUser(teamAdmin.account.id, "teamadmin", "团队管理员");
  execute(
    KEYS_DB,
    "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (" +
      sqlQuote(orgAdmin.account.id) + ",'org-a','org_admin',1);",
  );
  execute(
    KEYS_DB,
    "INSERT OR REPLACE INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES (" +
      sqlQuote(teamAdmin.account.id) + ",'org-a','org_member',1);",
  );
  execute(
    KEYS_DB,
    "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('tm-a'," +
      sqlQuote(teamAdmin.account.id) + ",'admin',1);",
  );
  const orgAdminEmail = "orgadmin@example.com";
  const emailReauth = await rootApi.reauth(P_ROOT, "account.email", orgAdmin.account.id);
  const emailRes = await rootApi.req(
    "PUT",
    "/api/auth/accounts/" + encodeURIComponent(orgAdmin.account.id) + "/email",
    { email: orgAdminEmail, verified: false },
    { "x-reauth-token": emailReauth },
  );
  assert(emailRes.status === 200 && emailRes.json?.account?.email === orgAdminEmail, "设置账号权威邮箱");

  // ── 1. 平台超管配置：邮件、模板、策略 ─────────────────────────
  const rootUI = await uiLogin(browser, "root", P_ROOT);
  const rootPage = rootUI.page;
  await rootPage.getByRole("link", { name: "账号入驻", exact: true }).first().waitFor({ timeout: 15000 });
  await gotoPath(rootPage, "/onboarding");
  await rootPage.getByRole("heading", { name: "账号入驻", exact: true }).waitFor({ timeout: 15000 });
  await rootPage.locator("#mail-host").waitFor({ timeout: 15000 });
  assert((await rootPage.evaluate(() => document.body.innerText)).includes("密钥可用"), "页面显示邮件密钥可用");

  if (!(await rootPage.locator("#mail-enabled").isChecked())) await rootPage.locator("#mail-enabled").check();
  await rootPage.locator("#mail-host").fill("127.0.0.1");
  await rootPage.locator("#mail-port").fill(String(smtpPort));
  await rootPage.locator("#mail-security").selectOption("none");
  await rootPage.locator("#mail-from-address").fill("noreply@example.com");
  await rootPage.locator("#mail-from-name").fill("入驻测试");
  await rootPage.locator("#mail-site-name").fill("入驻测试站点");
  await rootPage.locator("#mail-support-email").fill("support@example.com");
  await rootPage.locator("#mail-public-base-url").fill(BASE);
  await rootPage.getByRole("button", { name: "保存邮件配置", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并保存");
  await rootPage.getByText("邮件配置已保存。", { exact: true }).waitFor({ timeout: 15000 });

  const mailSettings = await rootApi.req("GET", "/api/onboarding/mail");
  assert(mailSettings.status === 200 && mailSettings.json.enabled === true, "系统邮件已启用");
  assert(
    mailSettings.json.host === "127.0.0.1" &&
      mailSettings.json.port === smtpPort &&
      mailSettings.json.security === "none" &&
      mailSettings.json.public_base_url === BASE,
    "系统邮件配置已保存",
  );
  assert(mailSettings.json.secret_key_available === true && mailSettings.json.password_configured === false, "邮件密钥状态");
  assert(!("password_ciphertext" in mailSettings.json) && !("password" in mailSettings.json), "邮件配置不返回密文或密码");

  await rootPage.locator("#mail-test-to").fill("root-test@example.com");
  await rootPage.getByRole("button", { name: "发送测试邮件", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并发送");
  const testMail = await waitForMail(
    (m) => (m.rcpt_to || []).includes("root-test@example.com") && String(m.subject || "").includes("系统邮件测试"),
    "测试发送邮件到达本机 SMTP",
  );
  assert(testMail.text.includes("入驻测试站点"), "测试邮件包含站点名称");
  await waitDeliverySent("root-test@example.com", "测试邮件投递成功");

  await openTab(rootPage, "邀请模板");
  await rootPage.locator("#template-subject").waitFor({ timeout: 15000 });
  await rootPage.getByRole("button", { name: "预览模板", exact: true }).click();
  const previewPanel = rootPage.locator('[data-testid="template-preview"]');
  await previewPanel.waitFor({ timeout: 15000 });
  const previewText = await previewPanel.innerText();
  assert(previewText.includes(BASE + "/accept-invite#token=preview-token-not-real"), "模板预览使用服务端 public_base_url");
  assert(!previewText.includes("{{") && !previewText.includes("}}"), "模板预览完成变量替换");

  await rootPage.locator("#template-test-to").fill("template-test@example.com");
  await rootPage.getByRole("button", { name: "测试发送", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并发送");
  const templateMail = await waitForMail(
    (m) => (m.rcpt_to || []).includes("template-test@example.com"),
    "模板测试邮件到达本机 SMTP",
  );
  assert(String(templateMail.subject || "").length > 0, "模板测试邮件包含主题");
  await waitDeliverySent("template-test@example.com", "模板测试邮件投递成功");

  const templatesBefore = await rootApi.req("GET", "/api/onboarding/mail/templates");
  assert(templatesBefore.status === 200 && Array.isArray(templatesBefore.json.templates), "读取邮件模板");
  const accountTemplateBefore = templatesBefore.json.templates.find((t) => t.template_key === "account_invite");
  assert(accountTemplateBefore && Number(accountTemplateBefore.version) >= 1, "账号邀请默认模板版本");
  const versionBefore = Number(accountTemplateBefore.version);
  const originalSubject = accountTemplateBefore.subject;
  await rootPage.locator("#template-subject").fill(originalSubject + " 回归");
  await rootPage.getByRole("button", { name: "保存模板", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并保存");
  await rootPage.getByText("模板已保存，当前版本 " + (versionBefore + 1) + "。", { exact: true }).waitFor({ timeout: 15000 });
  const savedTemplates = await rootApi.req("GET", "/api/onboarding/mail/templates");
  const savedAccountTemplate = savedTemplates.json.templates.find((t) => t.template_key === "account_invite");
  assert(Number(savedAccountTemplate.version) === versionBefore + 1 && savedAccountTemplate.subject.endsWith("回归"), "模板保存生成新版本");

  await rootPage.getByRole("button", { name: "恢复默认", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并恢复");
  await rootPage.getByText("已恢复内置默认模板，当前版本 " + (versionBefore + 2) + "。", { exact: true }).waitFor({ timeout: 15000 });
  const resetTemplates = await rootApi.req("GET", "/api/onboarding/mail/templates");
  const resetAccountTemplate = resetTemplates.json.templates.find((t) => t.template_key === "account_invite");
  assert(
    Number(resetAccountTemplate.version) === versionBefore + 2 && resetAccountTemplate.subject === originalSubject,
    "恢复默认模板生成新版本并还原内容",
  );

  await openTab(rootPage, "自助注册与默认开通");
  await rootPage.locator("#policy-self-registration-enabled").waitFor({ timeout: 15000 });
  if (!(await rootPage.locator("#policy-self-registration-enabled").isChecked())) {
    await rootPage.locator("#policy-self-registration-enabled").check();
  }
  await rootPage.locator("#policy-allowed-domains").fill("example.com");
  await rootPage.locator("#policy-default-org").fill("org-a");
  await rootPage.locator("#policy-default-team").fill("tm-a");
  await rootPage.locator("#policy-default-project").fill("p-a");
  await rootPage.locator("#policy-default-models").fill("m-one\nm-two");
  if (!(await rootPage.locator("#policy-confirm-impact").isChecked())) await rootPage.locator("#policy-confirm-impact").check();
  await rootPage.getByRole("button", { name: "保存策略", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并保存");
  await rootPage.getByText("入驻策略已保存，自助注册已开启。", { exact: true }).waitFor({ timeout: 15000 });
  const policySaved = await rootApi.req("GET", "/api/onboarding/policy");
  assert(policySaved.status === 200 && policySaved.json.self_registration_enabled === true, "自助注册已开启");
  assert(policySaved.json.validation?.valid === true, "入驻策略校验通过");
  assert(
    JSON.stringify(policySaved.json.allowed_email_domains) === JSON.stringify(["example.com"]) &&
      policySaved.json.default_role === "internal_member" &&
      JSON.stringify(policySaved.json.default_models) === JSON.stringify(["m-one", "m-two"]),
    "入驻策略字段落库",
  );

  // ── 2. 自助注册、验证与默认开通 ───────────────────────────────
  const publicCtx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const publicPage = await publicCtx.newPage();
  await gotoPath(publicPage, "/");
  await publicPage.locator("#username").waitFor({ timeout: 15000 });
  await publicPage.getByRole("link", { name: "申请注册" }).waitFor({ timeout: 15000 });
  await publicPage.getByRole("link", { name: "申请注册" }).click();
  await publicPage.locator("#register-email").waitFor({ timeout: 15000 });

  const outsiderSuccess = await submitRegistration(publicPage, "outsider@gmail.com");
  assert(outsiderSuccess.includes(GENERIC_REGISTER_MESSAGE), "白名单外邮箱返回统一成功提示");
  assert(outsiderSuccess.includes("请联系外部组织管理员邀请加入"), "白名单外邮箱显示中性引导");
  assert(
    queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_registration_requests WHERE email='outsider@gmail.com'").n === 0,
    "白名单外邮箱不创建注册请求",
  );
  assert(!readMails().some((m) => (m.rcpt_to || []).includes("outsider@gmail.com")), "白名单外邮箱不发送验证邮件");

  const aliceSuccess = await submitRegistration(publicPage, "alice@example.com");
  assert(aliceSuccess.includes(GENERIC_REGISTER_MESSAGE), "白名单邮箱返回统一成功提示");
  assert(aliceSuccess.includes("请联系外部组织管理员邀请加入"), "白名单邮箱与白名单外显示同一中性引导");
  const aliceMail = await waitForMail(
    (m) => (m.rcpt_to || []).includes("alice@example.com") && mailLinkFor(m, "/register/verify"),
    "注册验证邮件到达本机 SMTP",
  );
  const aliceMailLink = mailLinkFor(aliceMail, "/register/verify");
  assert(aliceMailLink.url.startsWith(BASE + "/register/verify#token="), "验证链接基于 public_base_url");
  secrets.push(aliceMailLink.token);
  const aliceMailCountBefore = readMails().filter((m) => (m.rcpt_to || []).includes("alice@example.com")).length;

  const verifyPage = await publicCtx.newPage();
  const aliceVerifyDone = await verifyRegistration(verifyPage, aliceMailLink.url, P_ALICE, "Alice 测试", "alice@example.com");
  assert(aliceVerifyDone.includes("账号已激活") && aliceVerifyDone.includes("现在可以使用该邮箱和刚才设置的密码登录管理面。"), "注册验证成功页");
  await verifyPage.close();

  const aliceAccount = queryOne(ADMIN_DB, "SELECT * FROM admin_accounts WHERE login_name='alice@example.com'");
  assert(aliceAccount && aliceAccount.kind === "internal" && aliceAccount.status === "active", "注册账号写入管理库");
  assert(Boolean(aliceAccount.email) && Boolean(aliceAccount.email_verified_at) && aliceAccount.display_name === "Alice 测试", "注册邮箱已验证");
  const aliceRole = queryOne(ADMIN_DB, "SELECT role FROM admin_account_roles WHERE account_id=" + sqlQuote(aliceAccount.id));
  assert(aliceRole && aliceRole.role === "internal_member", "自助注册默认角色 internal_member");
  const aliceJob = queryOne(
    ADMIN_DB,
    "SELECT id, status FROM admin_onboarding_jobs WHERE source_kind='registration' AND payload_json LIKE " +
      sqlQuote("%" + aliceAccount.id + "%") + " ORDER BY rowid DESC LIMIT 1",
  );
  assert(aliceJob && aliceJob.status === "applied", "注册默认开通任务已应用");
  const aliceIdentityUser = queryOne(KEYS_DB, "SELECT * FROM users WHERE id=" + sqlQuote(aliceAccount.id));
  assert(aliceIdentityUser && aliceIdentityUser.kind === "internal" && aliceIdentityUser.status === "active", "默认开通同步身份库用户");
  const aliceOrgMem = query(
    KEYS_DB,
    "SELECT * FROM organization_memberships WHERE user_id=" + sqlQuote(aliceAccount.id) + " AND organization_id='org-a'",
  );
  assert(aliceOrgMem.length === 1 && aliceOrgMem[0].user_role === "org_member" && aliceOrgMem[0].enabled === 1, "默认组织成员关系");
  const aliceTeamMem = query(
    KEYS_DB,
    "SELECT * FROM team_memberships WHERE user_id=" + sqlQuote(aliceAccount.id) + " AND team_id='tm-a'",
  );
  assert(aliceTeamMem.length === 1 && aliceTeamMem[0].role === "user" && aliceTeamMem[0].enabled === 1, "默认团队成员关系");
  const teamAModels = JSON.parse(queryOne(KEYS_DB, "SELECT models FROM teams WHERE id='tm-a'").models || "[]");
  const projectAModels = JSON.parse(queryOne(KEYS_DB, "SELECT models FROM projects WHERE id='p-a'").models || "[]");
  assert(teamAModels.includes("m-one") && teamAModels.includes("m-two"), "默认模型写入默认团队");
  assert(projectAModels.includes("m-one") && projectAModels.includes("m-two"), "默认模型写入默认项目");
  await waitDeliverySent("alice@example.com", "注册验证邮件投递成功");

  const duplicateSuccess = await submitRegistration(publicPage, "alice@example.com");
  assert(duplicateSuccess.includes(GENERIC_REGISTER_MESSAGE), "已有账号提交返回同一成功提示");
  assert(
    queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_registration_requests WHERE email='alice@example.com'").n === 1,
    "已有账号不创建重复注册请求",
  );
  assert(
    readMails().filter((m) => (m.rcpt_to || []).includes("alice@example.com")).length === aliceMailCountBefore,
    "已有账号不发送新验证邮件",
  );

  const aliceUI = await uiLogin(browser, "alice@example.com", P_ALICE);
  await aliceUI.page.locator("h1", { hasText: "安全设置" }).waitFor({ timeout: 15000 });
  assert(aliceUI.page.url().endsWith("/security"), "内部成员默认落到安全设置");
  const aliceShellText = await aliceUI.page.evaluate(() => document.body.innerText);
  assert(aliceShellText.includes("组织管理") && aliceShellText.includes("团队管理"), "内部成员看到绑定范围导航");
  assert(
    !aliceShellText.includes("账号入驻") && !aliceShellText.includes("权限对照") && !aliceShellText.includes("接入方"),
    "内部成员看不到入驻、权限对照与全局配置导航",
  );
  const aliceApi = await apiLogin("alice@example.com", P_ALICE);
  const aliceSession = await aliceApi.req("GET", "/api/auth/session");
  assert(aliceSession.status === 200 && aliceSession.json.permissions.role === "internal_member", "注册账号会话角色 internal_member");
  const aliceActions = aliceSession.json.permissions.actions;
  for (const action of ["identity.read", "catalog.read", "key.read", "usage.summary.read", "user.read", "team.read", "project.read", "team.invite"]) {
    assert(aliceActions.includes(action), "internal_member 应包含绑定范围动作：" + action);
  }
  for (const action of ["onboarding.read", "onboarding.write", "org.invite", "sso.write", "config.read", "audit.read", "account.read", "chat.use"]) {
    assert(!aliceActions.includes(action), "internal_member 不应包含动作：" + action);
  }
  await aliceUI.ctx.close();

  // ── 3. 组织邀请生命周期（创建、复制链接、邮件、重发失效、撤销）──
  await gotoPath(rootPage, "/organizations/org-a");
  await rootPage.getByRole("heading", { name: "示例组织", exact: true }).waitFor({ timeout: 15000 });
  await rootPage.getByRole("button", { name: "邀请成员", exact: true }).click();
  const orgDialog = rootPage.getByRole("dialog");
  await orgDialog.getByText("邀请成员加入组织", { exact: true }).waitFor({ timeout: 15000 });
  await orgDialog.locator("#invitation-email").fill("bob@partner.example");
  await orgDialog.locator("#invitation-role").selectOption("org_member");
  await orgDialog.locator("#invitation-team-tm-a").check();
  await orgDialog.getByRole("button", { name: "发送邀请", exact: true }).click();
  await orgDialog.getByText("邀请已创建", { exact: true }).waitFor({ timeout: 15000 });
  const bobLink = await copyLinkFromDialog(rootPage, orgDialog);
  const bobToken = tokenFromLink(bobLink);
  secrets.push(bobToken);
  await orgDialog.getByRole("button", { name: "完成", exact: true }).click();
  await orgDialog.waitFor({ state: "detached", timeout: 15000 });

  const bobMail = await waitForMail(
    (m) => (m.rcpt_to || []).includes("bob@partner.example") && mailLinkFor(m, "/accept-invite"),
    "组织邀请邮件到达本机 SMTP",
  );
  const bobMailLink = mailLinkFor(bobMail, "/accept-invite");
  assert(bobMailLink.url.startsWith(BASE + "/accept-invite#token="), "邀请邮件链接基于 public_base_url");
  assert(bobMailLink.token === bobToken, "邀请邮件与页面复制链接令牌一致");
  await waitDeliverySent("bob@partner.example", "组织邀请邮件投递成功");
  await rootPage.getByRole("button", { name: "刷新", exact: true }).click();
  await waitUntil(async () => {
    const text = await rootPage.locator("tr[data-invitation-id]").filter({ hasText: "bob@partner.example" }).first().innerText().catch(() => "");
    return text.includes("已发送");
  }, "邀请记录刷新后显示投递已发送", { timeoutMs: 15000 });

  let bobRow = await waitInvitationRow(rootPage, "bob@partner.example");
  await bobRow.getByText("待接受", { exact: true }).waitFor({ timeout: 15000 });
  await bobRow.getByText("已发送", { exact: true }).waitFor({ timeout: 15000 });

  const bobMailsBeforeResend = readMails().filter((m) => (m.rcpt_to || []).includes("bob@partner.example")).length;
  await bobRow.getByRole("button", { name: "重发", exact: true }).click();
  await rootPage.getByText("重发后旧链接立即失效", { exact: false }).waitFor({ timeout: 15000 });
  const resendCode = rootPage.locator("code").filter({ hasText: "/accept-invite#token=" }).last();
  await resendCode.waitFor({ timeout: 15000 });
  const bobResentLink = (await resendCode.textContent())?.trim() || "";
  const bobResentToken = tokenFromLink(bobResentLink);
  assert(bobResentToken !== bobToken, "重发生成新一次性令牌");
  secrets.push(bobResentToken);
  const bobResentMail = await waitForMail(
    (m) =>
      (m.rcpt_to || []).includes("bob@partner.example") &&
      mailLinkFor(m, "/accept-invite")?.token === bobResentToken,
    "重发邀请邮件到达本机 SMTP",
  );
  assert(Boolean(bobResentMail), "重发邮件使用新令牌");
  assert(
    readMails().filter((m) => (m.rcpt_to || []).includes("bob@partner.example")).length > bobMailsBeforeResend,
    "重发新增邀请邮件",
  );
  await waitDeliverySent("bob@partner.example", "重发邀请邮件投递成功");
  const oldInfo = await rootApi.req("POST", "/api/auth/invite/info", { token: bobToken });
  assert(oldInfo.status === 200 && oldInfo.json.valid === false, "重发后旧链接失效");
  const newInfo = await rootApi.req("POST", "/api/auth/invite/info", { token: bobResentToken });
  assert(newInfo.status === 200 && newInfo.json.valid === true, "重发后新链接有效");
  assert(
    newInfo.json.target_type === "organization" &&
      newInfo.json.organization_name === "示例组织" &&
      newInfo.json.role_label === "组织成员" &&
      newInfo.json.requires_password === true &&
      (newInfo.json.initial_teams || []).some((t) => t.id === "tm-a" && t.name === "团队 A"),
    "组织邀请信息完整",
  );

  // 撤销：另一条邀请
  await rootPage.getByRole("button", { name: "邀请成员", exact: true }).click();
  const orgDialog2 = rootPage.getByRole("dialog");
  await orgDialog2.getByText("邀请成员加入组织", { exact: true }).waitFor({ timeout: 15000 });
  await orgDialog2.locator("#invitation-email").fill("carol@partner.example");
  await orgDialog2.locator("#invitation-role").selectOption("org_member");
  await orgDialog2.getByRole("button", { name: "发送邀请", exact: true }).click();
  await orgDialog2.getByText("邀请已创建", { exact: true }).waitFor({ timeout: 15000 });
  const carolLinkCode = orgDialog2.locator("code").filter({ hasText: "/accept-invite#token=" }).first();
  await carolLinkCode.waitFor({ timeout: 15000 });
  const carolLink = (await carolLinkCode.textContent())?.trim() || "";
  const carolToken = tokenFromLink(carolLink);
  secrets.push(carolToken);
  await orgDialog2.getByRole("button", { name: "完成", exact: true }).click();
  await orgDialog2.waitFor({ state: "detached", timeout: 15000 });
  await waitForMail(
    (m) => (m.rcpt_to || []).includes("carol@partner.example"),
    "撤销前邀请邮件到达本机 SMTP",
  );
  const carolRow = await waitInvitationRow(rootPage, "carol@partner.example");
  await carolRow.getByRole("button", { name: "撤销", exact: true }).click();
  await waitUntil(async () => (await carolRow.innerText()).includes("已撤销"), "邀请撤销后列表状态更新", { timeoutMs: 15000 });
  const carolInfo = await rootApi.req("POST", "/api/auth/invite/info", { token: carolToken });
  assert(carolInfo.status === 200 && carolInfo.json.valid === false, "撤销后邀请链接失效");
  const carolAccept = await new Client().req("POST", "/api/auth/invite/accept", { token: carolToken, password: P_BOB });
  assert(carolAccept.status === 400 && carolAccept.json.error === "invite_invalid", "撤销后拒绝接受邀请");

  // 新账号接受（Bob）
  const bobCtx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const bobPage = await bobCtx.newPage();
  const bobDone = await acceptNewInvite(bobPage, bobResentLink, P_BOB, "Bob 伙伴", [
    "组织：示例组织",
    "角色：组织成员",
    "初始团队：团队 A",
    "邮箱：bob@partner.example",
  ]);
  assert(bobPage.url().endsWith("/security") && bobDone.includes("安全设置"), "新账号接受邀请后自动进入管理面");
  await bobCtx.close();
  const bobAccount = queryOne(ADMIN_DB, "SELECT * FROM admin_accounts WHERE login_name='bob@partner.example'");
  assert(bobAccount && bobAccount.kind === "external" && bobAccount.status === "active" && bobAccount.email_verified_at, "邀请创建外部账号");
  assert(
    queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_account_roles WHERE account_id=" + sqlQuote(bobAccount.id)).n === 0,
    "外部邀请账号不授予全局角色",
  );
  const bobOrgMem = query(
    KEYS_DB,
    "SELECT * FROM organization_memberships WHERE user_id=" + sqlQuote(bobAccount.id) + " AND organization_id='org-a'",
  );
  assert(bobOrgMem.length === 1 && bobOrgMem[0].user_role === "org_member" && bobOrgMem[0].enabled === 1, "组织邀请写入组织成员关系");
  const bobTeamMem = query(
    KEYS_DB,
    "SELECT * FROM team_memberships WHERE user_id=" + sqlQuote(bobAccount.id) + " AND team_id='tm-a'",
  );
  assert(bobTeamMem.length === 1 && bobTeamMem[0].role === "user" && bobTeamMem[0].enabled === 1, "组织邀请写入初始团队");
  const bobJob = queryOne(
    ADMIN_DB,
    "SELECT status FROM admin_onboarding_jobs WHERE source_kind='invitation' AND payload_json LIKE " +
      sqlQuote("%" + bobAccount.id + "%") + " ORDER BY rowid DESC LIMIT 1",
  );
  assert(bobJob && bobJob.status === "applied", "组织邀请开通任务已应用");

  // 已有账号接受（Alice，不重置密码/全局角色）
  const aliceHashBefore = aliceAccount.password_hash;
  const existingInvite = await rootApi.req("POST", "/api/organizations/org-a/invitations", {
    email: "alice@example.com",
    role: "org_member",
    initial_team_ids: ["tm-a2"],
  });
  assert(existingInvite.status === 200 && existingInvite.json?.invite?.link, "创建已有账号组织邀请 status=" + existingInvite.status);
  const existingToken = existingInvite.json.invite.token;
  secrets.push(existingToken);
  await waitForMail(
    (m) => (m.rcpt_to || []).includes("alice@example.com") && mailLinkFor(m, "/accept-invite")?.token === existingToken,
    "已有账号邀请邮件到达本机 SMTP",
  );
  const aliceInviteCtx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const aliceInvitePage = await aliceInviteCtx.newPage();
  const aliceInviteDone = await acceptExistingInvite(aliceInvitePage, existingInvite.json.invite.link);
  assert(
    aliceInviteDone.includes("邀请已接受") && aliceInviteDone.includes("已加入目标组织或团队，请使用原账号登录管理面。"),
    "已有账号接受邀请成功页",
  );
  await aliceInviteCtx.close();
  const aliceAfter = queryOne(ADMIN_DB, "SELECT * FROM admin_accounts WHERE id=" + sqlQuote(aliceAccount.id));
  assert(aliceAfter.password_hash === aliceHashBefore, "已有账号接受邀请不重置密码");
  assert(
    queryOne(ADMIN_DB, "SELECT role FROM admin_account_roles WHERE account_id=" + sqlQuote(aliceAccount.id)).role === "internal_member",
    "已有账号接受邀请不改变全局角色",
  );
  const aliceTeamA2 = query(
    KEYS_DB,
    "SELECT * FROM team_memberships WHERE user_id=" + sqlQuote(aliceAccount.id) + " AND team_id='tm-a2'",
  );
  assert(aliceTeamA2.length === 1 && aliceTeamA2[0].role === "user" && aliceTeamA2[0].enabled === 1, "已有账号补写初始团队");

  // ── 4. 组织管理员与跨组织拒绝 ─────────────────────────────────
  const orgAdminUI = await uiLogin(browser, "orgadmin", P_ORGADMIN);
  await orgAdminUI.page.getByRole("link", { name: "组织管理", exact: true }).first().waitFor({ timeout: 15000 });
  await gotoPath(orgAdminUI.page, "/organizations/org-a");
  await orgAdminUI.page.getByRole("heading", { name: "示例组织", exact: true }).waitFor({ timeout: 15000 });
  await orgAdminUI.page.getByRole("button", { name: "邀请成员", exact: true }).click();
  const orgDialog3 = orgAdminUI.page.getByRole("dialog");
  await orgDialog3.getByText("邀请成员加入组织", { exact: true }).waitFor({ timeout: 15000 });
  await orgDialog3.locator("#invitation-email").fill("erin@partner.example");
  await orgDialog3.locator("#invitation-role").selectOption("org_member");
  await orgDialog3.getByRole("button", { name: "发送邀请", exact: true }).click();
  await orgDialog3.getByText("邀请已创建", { exact: true }).waitFor({ timeout: 15000 });
  const erinCode = orgDialog3.locator("code").filter({ hasText: "/accept-invite#token=" }).first();
  await erinCode.waitFor({ timeout: 15000 });
  secrets.push(tokenFromLink((await erinCode.textContent())?.trim() || ""));
  await orgDialog3.getByRole("button", { name: "完成", exact: true }).click();
  await orgDialog3.waitFor({ state: "detached", timeout: 15000 });
  await waitForMail((m) => (m.rcpt_to || []).includes("erin@partner.example"), "组织管理员邀请邮件到达本机 SMTP");
  await gotoPath(orgAdminUI.page, "/organizations/org-b");
  await orgAdminUI.page.getByText("读取组织详情失败", { exact: true }).waitFor({ timeout: 15000 });
  const orgBErrorText = await orgAdminUI.page.evaluate(() => document.body.innerText);
  assert(orgBErrorText.includes("organization_not_found"), "组织管理员跨组织详情被拒");
  assert((await orgAdminUI.page.getByRole("button", { name: "邀请成员", exact: true }).count()) === 0, "跨组织不显示邀请入口");
  await orgAdminUI.ctx.close();

  const orgAdminApi = await apiLogin("orgadmin", P_ORGADMIN);
  const orgCrossList = await orgAdminApi.req("GET", "/api/organizations/org-b/invitations");
  assert(orgCrossList.status === 403 && orgCrossList.json.error === "out_of_scope", "组织管理员跨组织列表被拒");
  const orgCrossCreate = await orgAdminApi.req("POST", "/api/organizations/org-b/invitations", {
    email: "cross@partner.example",
    role: "org_member",
  });
  assert(orgCrossCreate.status === 403 && orgCrossCreate.json.error === "out_of_scope", "组织管理员跨组织创建被拒");
  assert((await orgAdminApi.req("GET", "/api/organizations/org-a/invitations")).status === 200, "组织管理员可读本组织邀请");

  // ── 5. 团队管理员边界与团队邀请 ───────────────────────────────
  const teamAdminUI = await uiLogin(browser, "teamadmin", P_TEAMADMIN);
  await teamAdminUI.page.getByRole("link", { name: "团队管理", exact: true }).first().waitFor({ timeout: 15000 });
  const teamAdminShell = await teamAdminUI.page.evaluate(() => document.body.innerText);
  assert(!teamAdminShell.includes("账号入驻") && !teamAdminShell.includes("权限对照"), "团队管理员看不到入驻与权限对照入口");
  await gotoPath(teamAdminUI.page, "/teams/tm-a");
  await teamAdminUI.page.getByRole("heading", { name: "团队 A", exact: true }).waitFor({ timeout: 15000 });
  await teamAdminUI.page.getByRole("button", { name: "邀请成员", exact: true }).click();
  const teamDialog = teamAdminUI.page.getByRole("dialog");
  await teamDialog.getByText("邀请成员加入团队", { exact: true }).waitFor({ timeout: 15000 });
  await teamDialog.locator("#invitation-email").fill("newbie@partner.example");
  await teamDialog.getByRole("button", { name: "发送邀请", exact: true }).click();
  await teamDialog.getByRole("alert").waitFor({ timeout: 15000 });
  const teamDenyText = await teamDialog.getByRole("alert").innerText();
  assert(teamDenyText.includes("无权操作该目标"), "团队管理员邀请新邮箱新增组织成员被拒并显示清晰错误");
  assert(
    queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_invitations WHERE email='newbie@partner.example'").n === 0,
    "被拒的团队邀请不落库",
  );
  await teamDialog.locator("#invitation-email").fill(orgAdminEmail);
  await teamDialog.getByRole("button", { name: "发送邀请", exact: true }).click();
  await teamDialog.getByText("邀请已创建", { exact: true }).waitFor({ timeout: 15000 });
  const teamExistingCode = teamDialog.locator("code").filter({ hasText: "/accept-invite#token=" }).first();
  await teamExistingCode.waitFor({ timeout: 15000 });
  const teamExistingLink = (await teamExistingCode.textContent())?.trim() || "";
  const teamExistingToken = tokenFromLink(teamExistingLink);
  secrets.push(teamExistingToken);
  await teamDialog.getByRole("button", { name: "完成", exact: true }).click();
  await teamDialog.waitFor({ state: "detached", timeout: 15000 });
  await waitForMail(
    (m) => (m.rcpt_to || []).includes(orgAdminEmail) && mailLinkFor(m, "/accept-invite")?.token === teamExistingToken,
    "团队管理员邀请邮件到达本机 SMTP",
  );
  const teamExistingCtx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const teamExistingPage = await teamExistingCtx.newPage();
  const teamExistingDone = await acceptExistingInvite(teamExistingPage, teamExistingLink);
  assert(teamExistingDone.includes("邀请已接受"), "团队管理员邀请已有账号成功接受");
  await teamExistingCtx.close();
  const orgAdminTeamMem = query(
    KEYS_DB,
    "SELECT * FROM team_memberships WHERE user_id=" + sqlQuote(orgAdmin.account.id) + " AND team_id='tm-a'",
  );
  assert(orgAdminTeamMem.length === 1 && orgAdminTeamMem[0].role === "user" && orgAdminTeamMem[0].enabled === 1, "团队管理员邀请已有账号写入团队成员关系");

  const teamAdminApi = await apiLogin("teamadmin", P_TEAMADMIN);
  assert((await teamAdminApi.req("GET", "/api/teams/tm-a/invitations")).status === 200, "团队管理员可读本团队邀请");
  for (const method of ["GET", "POST"]) {
    const cross = method === "GET"
      ? await teamAdminApi.req("GET", "/api/teams/tm-b/invitations")
      : await teamAdminApi.req("POST", "/api/teams/tm-b/invitations", { email: orgAdminEmail, role: "user" });
    assert(cross.status === 403 && cross.json.error === "out_of_scope", "团队管理员跨团队被拒：" + method);
  }
  const teamOrgInv = await teamAdminApi.req("GET", "/api/organizations/org-a/invitations");
  assert(teamOrgInv.status === 403 && teamOrgInv.json.action === "org.invite", "内部成员无组织邀请权限");
  const teamOnboarding = await teamAdminApi.req("GET", "/api/onboarding/mail");
  assert(teamOnboarding.status === 403 && teamOnboarding.json.action === "onboarding.read", "内部成员无入驻配置读权限");
  await gotoPath(teamAdminUI.page, "/onboarding");
  await teamAdminUI.page.locator("h1", { hasText: "安全设置" }).waitFor({ timeout: 15000 });
  assert(teamAdminUI.page.url().endsWith("/security"), "内部成员访问入驻页被转到安全设置");
  await teamAdminUI.ctx.close();

  // 平台超管创建团队邀请（新账号，含组织成员关系）
  await gotoPath(rootPage, "/teams/tm-a");
  await rootPage.getByRole("heading", { name: "团队 A", exact: true }).waitFor({ timeout: 15000 });
  await rootPage.getByRole("button", { name: "邀请成员", exact: true }).click();
  const teamDialogRoot = rootPage.getByRole("dialog");
  await teamDialogRoot.getByText("邀请成员加入团队", { exact: true }).waitFor({ timeout: 15000 });
  await teamDialogRoot.locator("#invitation-email").fill("dave@partner.example");
  await teamDialogRoot.locator("#invitation-role").selectOption("user");
  await teamDialogRoot.getByRole("button", { name: "发送邀请", exact: true }).click();
  await teamDialogRoot.getByText("邀请已创建", { exact: true }).waitFor({ timeout: 15000 });
  const daveCode = teamDialogRoot.locator("code").filter({ hasText: "/accept-invite#token=" }).first();
  await daveCode.waitFor({ timeout: 15000 });
  const daveLink = (await daveCode.textContent())?.trim() || "";
  secrets.push(tokenFromLink(daveLink));
  await teamDialogRoot.getByRole("button", { name: "完成", exact: true }).click();
  await teamDialogRoot.waitFor({ state: "detached", timeout: 15000 });
  await waitForMail((m) => (m.rcpt_to || []).includes("dave@partner.example"), "团队邀请邮件到达本机 SMTP");
  const daveCtx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const davePage = await daveCtx.newPage();
  const daveDone = await acceptNewInvite(davePage, daveLink, P_DAVE, "Dave 成员", [
    "组织：示例组织",
    "团队：团队 A",
    "邮箱：dave@partner.example",
  ]);
  assert(davePage.url().endsWith("/security") && daveDone.includes("安全设置"), "团队邀请新账号接受后自动进入管理面");
  await daveCtx.close();
  const daveAccount = queryOne(ADMIN_DB, "SELECT * FROM admin_accounts WHERE login_name='dave@partner.example'");
  assert(daveAccount && daveAccount.kind === "external" && daveAccount.email_verified_at, "团队邀请创建外部账号");
  const daveOrgMem = query(
    KEYS_DB,
    "SELECT * FROM organization_memberships WHERE user_id=" + sqlQuote(daveAccount.id) + " AND organization_id='org-a'",
  );
  assert(daveOrgMem.length === 1 && daveOrgMem[0].user_role === "org_member" && daveOrgMem[0].enabled === 1, "团队邀请补写组织成员关系");
  const daveTeamMem = query(
    KEYS_DB,
    "SELECT * FROM team_memberships WHERE user_id=" + sqlQuote(daveAccount.id) + " AND team_id='tm-a'",
  );
  assert(daveTeamMem.length === 1 && daveTeamMem[0].role === "user" && daveTeamMem[0].enabled === 1, "团队邀请写入团队成员关系");

  // ── 6. 发信失败降级、复制链接与投递重试 ─────────────────────────
  await waitUntil(
    () => queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries WHERE status IN ('pending','sending')").n === 0,
    "等待此前邮件投递全部完成",
    { timeoutMs: 20000 },
  );
  await stopChild(smtpChild);
  smtpChild = null;

  await gotoPath(rootPage, "/organizations/org-a");
  await rootPage.getByRole("heading", { name: "示例组织", exact: true }).waitFor({ timeout: 15000 });
  await rootPage.getByRole("button", { name: "邀请成员", exact: true }).click();
  const failDialog = rootPage.getByRole("dialog");
  await failDialog.getByText("邀请成员加入组织", { exact: true }).waitFor({ timeout: 15000 });
  await failDialog.locator("#invitation-email").fill("fail@partner.example");
  await failDialog.locator("#invitation-role").selectOption("org_member");
  await failDialog.getByRole("button", { name: "发送邀请", exact: true }).click();
  await failDialog.getByText("邀请已创建", { exact: true }).waitFor({ timeout: 15000 });
  const failLink = await copyLinkFromDialog(rootPage, failDialog);
  const failToken = tokenFromLink(failLink);
  secrets.push(failToken);
  assert((await failDialog.innerText()).includes("邮件待发送") || (await failDialog.innerText()).includes("邮件发送中"), "SMTP 不可用时邀请仍创建成功并入队投递");
  await failDialog.getByRole("button", { name: "完成", exact: true }).click();
  await failDialog.waitFor({ state: "detached", timeout: 15000 });

  const failInvitation = queryOne(
    ADMIN_DB,
    "SELECT id FROM admin_invitations WHERE email='fail@partner.example' AND organization_id='org-a' ORDER BY rowid DESC LIMIT 1",
  );
  assert(failInvitation && failInvitation.id, "失败场景邀请已落库");
  const failDelivery = queryOne(
    ADMIN_DB,
    "SELECT id, status, attempts FROM admin_mail_deliveries WHERE related_kind='invitation' AND related_id=" +
      sqlQuote(failInvitation.id) + " ORDER BY rowid DESC LIMIT 1",
  );
  assert(failDelivery && failDelivery.id, "失败场景投递已入队");
  const failedRow = await exhaustDeliveryAttempts(failDelivery.id);
  assert(failedRow.status === "failed" && failedRow.attempts === 5 && failedRow.last_error === "smtp_connect_failed", "SMTP 失败重试耗尽后投递标记 failed");
  const failInfo = await rootApi.req("POST", "/api/auth/invite/info", { token: failToken });
  assert(failInfo.status === 200 && failInfo.json.valid === true, "投递失败后邀请仍有效");

  await gotoPath(rootPage, "/organizations/org-a");
  await rootPage.getByRole("heading", { name: "示例组织", exact: true }).waitFor({ timeout: 15000 });
  const failRow = await waitInvitationRow(rootPage, "fail@partner.example");
  await failRow.getByText("投递失败", { exact: true }).waitFor({ timeout: 15000 });
  const failRowText = await failRow.innerText();
  assert(failRowText.includes("无法连接 SMTP 服务器") && failRowText.includes("已尝试 5 次"), "邀请列表显示失败原因");

  const restarted = startSmtp(smtpPort);
  const restartedPort = await waitSmtpPort(restarted.portFile);
  assert(restartedPort === smtpPort, "本机 SMTP 在同一端口恢复");
  smtpChild = restarted.child;

  await gotoPath(rootPage, "/onboarding");
  await rootPage.getByRole("heading", { name: "账号入驻", exact: true }).waitFor({ timeout: 15000 });
  await openTab(rootPage, "投递记录");
  const deliveryRow = rootPage.locator("tbody tr").filter({ hasText: "fail@partner.example" }).first();
  await deliveryRow.waitFor({ timeout: 15000 });
  await deliveryRow.getByText("发送失败", { exact: true }).waitFor({ timeout: 15000 });
  const failedDeliveryRowText = await deliveryRow.innerText();
  assert(failedDeliveryRowText.includes("smtp_connect_failed") && failedDeliveryRowText.includes("第 5 次"), "投递记录显示失败原因与尝试次数");
  const failMailsBeforeRetry = readMails().filter((m) => (m.rcpt_to || []).includes("fail@partner.example")).length;
  await deliveryRow.getByRole("button", { name: "重试投递", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并重试");
  await rootPage.getByText("投递已重新入队", { exact: false }).waitFor({ timeout: 15000 });
  await waitForMail((m) => (m.rcpt_to || []).includes("fail@partner.example"), "重试后邀请邮件到达本机 SMTP");
  assert(
    readMails().filter((m) => (m.rcpt_to || []).includes("fail@partner.example")).length > failMailsBeforeRetry,
    "重试投递产生新邮件",
  );
  await waitUntil(() => {
    const row = latestDeliveryForRecipient("fail@partner.example");
    return row && row.status === "sent" && row.last_error === null ? row : null;
  }, "重试投递成功", { timeoutMs: 20000 });

  // ── 7. 开通任务失败与幂等重试 ─────────────────────────────────
  fs.writeFileSync(FAIL_FILE, "1");
  let failRegLink;
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    const success = await submitRegistration(page, "failprovision@example.com");
    assert(success.includes(GENERIC_REGISTER_MESSAGE), "失败场景注册提交成功提示");
    const mail = await waitForMail(
      (m) => (m.rcpt_to || []).includes("failprovision@example.com") && mailLinkFor(m, "/register/verify"),
      "失败场景验证邮件到达本机 SMTP",
    );
    failRegLink = mailLinkFor(mail, "/register/verify");
    secrets.push(failRegLink.token);
    const done = await verifyRegistration(page, failRegLink.url, P_FAILREG, "失败注册", "failprovision@example.com");
    assert(done.includes("账号已激活，但默认开通失败") && done.includes("请联系平台管理员重试开通任务。"), "注册页显示默认开通失败");
    await ctx.close();
  }
  const failRegAccount = queryOne(ADMIN_DB, "SELECT * FROM admin_accounts WHERE login_name='failprovision@example.com'");
  assert(failRegAccount && failRegAccount.kind === "internal" && failRegAccount.status === "active", "开通失败不清除已激活账号");
  const failRegJob = queryOne(
    ADMIN_DB,
    "SELECT id, status, last_error FROM admin_onboarding_jobs WHERE source_kind='registration' AND payload_json LIKE " +
      sqlQuote("%" + failRegAccount.id + "%") + " ORDER BY rowid DESC LIMIT 1",
  );
  assert(failRegJob && failRegJob.status === "failed" && Boolean(failRegJob.last_error), "注册开通任务标记 failed");
  assert(
    queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(failRegAccount.id)).n === 0 &&
      queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM team_memberships WHERE user_id=" + sqlQuote(failRegAccount.id)).n === 0,
    "开通失败时未写入成员关系",
  );
  assert(
    queryOne(ADMIN_DB, "SELECT role FROM admin_account_roles WHERE account_id=" + sqlQuote(failRegAccount.id)).role === "internal_member",
    "开通失败仍保留默认角色",
  );

  fs.rmSync(FAIL_FILE, { force: true });
  const regRetry = await rootApi.req("POST", "/api/onboarding/jobs/" + encodeURIComponent(failRegJob.id) + "/retry");
  assert(regRetry.status === 200 && regRetry.json?.ok === true && regRetry.json?.status === "applied", "注册开通任务重试成功 status=" + regRetry.status);
  assert(
    queryOne(ADMIN_DB, "SELECT status FROM admin_onboarding_jobs WHERE id=" + sqlQuote(failRegJob.id)).status === "applied",
    "注册开通任务状态 applied",
  );
  assert(
    queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(failRegAccount.id)).n === 1 &&
      queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM team_memberships WHERE user_id=" + sqlQuote(failRegAccount.id)).n === 1,
    "注册任务重试后成员关系各一条",
  );
  const regRetryAgain = await rootApi.req("POST", "/api/onboarding/jobs/" + encodeURIComponent(failRegJob.id) + "/retry");
  assert(regRetryAgain.status === 200 && regRetryAgain.json?.status === "applied", "注册开通任务重复重试幂等");
  assert(
    queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(failRegAccount.id)).n === 1 &&
      queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM team_memberships WHERE user_id=" + sqlQuote(failRegAccount.id)).n === 1,
    "重复重试不产生重复成员关系",
  );

  fs.writeFileSync(FAIL_FILE, "1");
  const invFailCreate = await rootApi.req("POST", "/api/organizations/org-a/invitations", {
    email: "invfail@partner.example",
    role: "org_member",
    initial_team_ids: ["tm-a"],
  });
  assert(invFailCreate.status === 200 && invFailCreate.json?.invite?.link, "失败场景邀请创建成功 status=" + invFailCreate.status);
  const invFailLink = invFailCreate.json.invite.link;
  const invFailToken = invFailCreate.json.invite.token;
  secrets.push(invFailToken);
  await waitForMail(
    (m) => (m.rcpt_to || []).includes("invfail@partner.example") && mailLinkFor(m, "/accept-invite")?.token === invFailToken,
    "失败场景邀请邮件到达本机 SMTP",
  );
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    const done = await acceptNewInvite(page, invFailLink, P_INVFAIL, "邀请失败", [
      "组织：示例组织",
    ], { expectEnterAdmin: false });
    assert(done.includes("邀请已接受，但默认开通失败") && done.includes("请联系管理员重试"), "邀请接受页显示默认开通失败");
    await ctx.close();
  }
  const invFailAccount = queryOne(ADMIN_DB, "SELECT * FROM admin_accounts WHERE login_name='invfail@partner.example'");
  assert(invFailAccount && invFailAccount.kind === "external" && invFailAccount.status === "active", "邀请开通失败保留外部账号");
  const invFailInvitation = queryOne(
    ADMIN_DB,
    "SELECT id FROM admin_invitations WHERE email='invfail@partner.example' ORDER BY rowid DESC LIMIT 1",
  );
  assert(invFailInvitation && invFailInvitation.id, "邀请开通失败场景邀请已落库");
  const invFailedList = await rootApi.req("GET", "/api/organizations/org-a/invitations");
  const invFailedRow = invFailedList.json.invitations.find((row) => row.email === "invfail@partner.example");
  assert(invFailedRow && invFailedRow.status === "failed", "邀请状态显示 failed");
  const invFailJob = queryOne(
    ADMIN_DB,
    "SELECT id, status, last_error FROM admin_onboarding_jobs WHERE source_kind='invitation' AND source_id=" +
      sqlQuote(invFailInvitation.id) + " LIMIT 1",
  );
  assert(invFailJob && invFailJob.status === "failed" && Boolean(invFailJob.last_error), "邀请开通任务标记 failed");
  assert(
    queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(invFailAccount.id)).n === 0 &&
      queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM team_memberships WHERE user_id=" + sqlQuote(invFailAccount.id)).n === 0,
    "邀请开通失败时未写入成员关系",
  );

  fs.rmSync(FAIL_FILE, { force: true });
  const invRetry = await rootApi.req("POST", "/api/onboarding/jobs/" + encodeURIComponent(invFailJob.id) + "/retry");
  assert(invRetry.status === 200 && invRetry.json?.ok === true && invRetry.json?.provisioning === "applied", "邀请开通任务重试成功 status=" + invRetry.status);
  assert(
    queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(invFailAccount.id)).n === 1 &&
      queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM team_memberships WHERE user_id=" + sqlQuote(invFailAccount.id)).n === 1,
    "邀请任务重试后成员关系各一条",
  );
  const invRetryAgain = await rootApi.req("POST", "/api/onboarding/jobs/" + encodeURIComponent(invFailJob.id) + "/retry");
  assert(invRetryAgain.status === 200 && invRetryAgain.json?.ok === true, "邀请开通任务重复重试幂等");
  assert(
    queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(invFailAccount.id)).n === 1 &&
      queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM team_memberships WHERE user_id=" + sqlQuote(invFailAccount.id)).n === 1,
    "邀请重复重试不产生重复成员关系",
  );
  const invListAfterRetry = await rootApi.req("GET", "/api/organizations/org-a/invitations");
  const invFailRow = invListAfterRetry.json.invitations.find((row) => row.email === "invfail@partner.example");
  assert(invFailRow && invFailRow.status === "accepted", "邀请重试后列表状态 accepted");

  // ── 8. 无权限角色界面裁剪与接口 403 ───────────────────────────
  const viewerUI = await uiLogin(browser, "viewer", P_VIEWER);
  await viewerUI.page.getByRole("link", { name: "组织管理", exact: true }).first().waitFor({ timeout: 15000 });
  const viewerShell = await viewerUI.page.evaluate(() => document.body.innerText);
  assert(viewerShell.includes("账号入驻") && !viewerShell.includes("权限对照"), "内部只读可见入驻只读入口、看不到权限对照");
  await gotoPath(viewerUI.page, "/organizations/org-a");
  await viewerUI.page.getByRole("heading", { name: "示例组织", exact: true }).waitFor({ timeout: 15000 });
  assert((await viewerUI.page.getByRole("button", { name: "邀请成员", exact: true }).count()) === 0, "无组织邀请权限不显示邀请按钮");
  const viewerOrgText = await viewerUI.page.evaluate(() => document.body.innerText);
  assert(!viewerOrgText.includes("邀请记录"), "无组织邀请权限不显示邀请记录");
  await gotoPath(viewerUI.page, "/onboarding");
  await viewerUI.page.getByRole("heading", { name: "账号入驻", exact: true }).waitFor({ timeout: 15000 });
  assert(!viewerUI.page.url().endsWith("/security"), "内部只读可按 onboarding.read 只读查看入驻页");
  assert((await viewerUI.page.getByRole("button", { name: "保存邮件配置", exact: true }).count()) === 0, "无 onboarding.write 不显示保存邮件配置");
  assert((await viewerUI.page.getByRole("button", { name: "保存策略", exact: true }).count()) === 0, "无 onboarding.write 不显示保存策略");
  await viewerUI.ctx.close();

  const externalUI = await uiLogin(browser, "extuser", P_EXT);
  await externalUI.page.locator("h1", { hasText: "安全设置" }).waitFor({ timeout: 15000 });
  const externalText = await externalUI.page.evaluate(() => document.body.innerText);
  assert(externalText.includes("当前账号暂无管理功能权限"), "外部账号显示无权限提示");
  assert(!externalText.includes("账号入驻") && !externalText.includes("权限对照"), "外部账号看不到入驻与权限对照入口");
  await externalUI.ctx.close();

  const viewerApi = await apiLogin("viewer", P_VIEWER);
  const externalApi = await apiLogin("extuser", P_EXT);
  for (const [path, name] of [["/api/onboarding/mail", "邮件配置"], ["/api/onboarding/policy", "入驻策略"], ["/api/onboarding/mail/templates", "模板"], ["/api/onboarding/deliveries", "投递记录"]]) {
    const viewerGet = await viewerApi.req("GET", path);
    assert(viewerGet.status === 200, "内部只读可读" + name);
    assert(!viewerGet.text.includes("password_ciphertext"), "内部只读读" + name + "不含凭据密文");
    const extGet = await externalApi.req("GET", path);
    assert(extGet.status === 403 && extGet.json.action === "onboarding.read", "外部账号读" + name + " 403");
  }
  for (const [client, label] of [[viewerApi, "内部只读"], [externalApi, "外部账号"]]) {
    const mailPut = await client.req("PUT", "/api/onboarding/mail", { enabled: false });
    assert(mailPut.status === 403 && mailPut.json.action === "onboarding.write", label + "写邮件配置 403");
    const testPost = await client.req("POST", "/api/onboarding/mail/test", { to: "blocked@example.com" });
    assert(testPost.status === 403 && testPost.json.action === "onboarding.write", label + "测试邮件 403");
    const policyPut = await client.req("PUT", "/api/onboarding/policy", { self_registration_enabled: false });
    assert(policyPut.status === 403 && policyPut.json.action === "onboarding.write", label + "写入驻策略 403");
    const orgList = await client.req("GET", "/api/organizations/org-a/invitations");
    assert(orgList.status === 403 && orgList.json.action === "org.invite", label + "读组织邀请 403");
    const orgCreate = await client.req("POST", "/api/organizations/org-a/invitations", {
      email: "denied@example.com",
      role: "org_member",
    });
    assert(orgCreate.status === 403 && orgCreate.json.action === "org.invite", label + "创建组织邀请 403");
    const teamList = await client.req("GET", "/api/teams/tm-a/invitations");
    assert(teamList.status === 403 && teamList.json.action === "team.invite", label + "读团队邀请 403");
    const teamCreate = await client.req("POST", "/api/teams/tm-a/invitations", {
      email: "denied@example.com",
      role: "user",
    });
    assert(teamCreate.status === 403 && teamCreate.json.action === "team.invite", label + "创建团队邀请 403");
  }
  const unreg = await externalApi.req("GET", "/api/onboarding/not-registered");
  assert(unreg.status === 403 && unreg.json.reason === "unregistered_route", "未登记入驻路由默认拒绝");

  // ── 9. 关闭自助注册后入口隐藏 ─────────────────────────────────
  await gotoPath(rootPage, "/onboarding");
  await rootPage.getByRole("heading", { name: "账号入驻", exact: true }).waitFor({ timeout: 15000 });
  await openTab(rootPage, "自助注册与默认开通");
  await rootPage.locator("#policy-self-registration-enabled").waitFor({ timeout: 15000 });
  if (await rootPage.locator("#policy-self-registration-enabled").isChecked()) {
    await rootPage.locator("#policy-self-registration-enabled").uncheck();
  }
  if (!(await rootPage.locator("#policy-confirm-impact").isChecked())) await rootPage.locator("#policy-confirm-impact").check();
  await rootPage.getByRole("button", { name: "保存策略", exact: true }).click();
  await confirmReauth(rootPage, P_ROOT, "验证并保存");
  await rootPage.getByText("入驻策略已保存。", { exact: true }).waitFor({ timeout: 15000 });
  assert((await rootApi.req("GET", "/api/onboarding/policy")).json.self_registration_enabled === false, "自助注册已关闭");

  const closedCtx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const closedPage = await closedCtx.newPage();
  await Promise.all([
    closedPage.waitForResponse((res) => res.url().includes("/api/auth/register/info") && res.request().method() === "GET"),
    gotoPath(closedPage, "/"),
  ]);
  await closedPage.locator("#username").waitFor({ timeout: 15000 });
  assert((await closedPage.getByRole("link", { name: "申请注册" }).count()) === 0, "关闭注册后登录页隐藏申请注册入口");
  await Promise.all([
    closedPage.waitForResponse((res) => res.url().includes("/api/auth/register/info") && res.request().method() === "GET"),
    gotoPath(closedPage, "/register"),
  ]);
  await closedPage.getByText("当前未开放自助注册。", { exact: true }).waitFor({ timeout: 15000 });
  await closedCtx.close();
  const lateRegister = await new Client().req("POST", "/api/auth/register", { email: "late@example.com" });
  assert(lateRegister.status === 200 && lateRegister.json?.ok === true && lateRegister.json.message === GENERIC_REGISTER_MESSAGE, "关闭注册后公开接口仍统一成功提示");
  assert(
    queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_registration_requests WHERE email='late@example.com'").n === 0,
    "关闭注册不创建注册请求",
  );
  assert(!readMails().some((m) => (m.rcpt_to || []).includes("late@example.com")), "关闭注册不发送验证邮件");

  // ── 10. 审计与零明文 ──────────────────────────────────────────
  await waitUntil(
    () => queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries WHERE status IN ('pending','sending')").n === 0,
    "等待全部邮件投递结束",
    { timeoutMs: 20000 },
  );
  const events = await rootApi.req("GET", "/api/auth/events?limit=500");
  assert(events.status === 200 && Array.isArray(events.json?.events) && events.json.events.length > 0, "读取认证与入驻审计");
  const eventNames = new Set(events.json.events.map((e) => e.event));
  for (const required of [
    "login_success",
    "account_created",
    "account_email_updated",
    "reauth_success",
    "mail_settings_updated",
    "mail_test_enqueued",
    "mail_template_saved",
    "mail_template_reset",
    "mail_template_test_enqueued",
    "onboarding_policy_updated",
    "registration_requested",
    "registration_completed",
    "invitation_created",
    "invitation_resent",
    "invitation_revoked",
    "invitation_accepted",
    "invitation_job_retried",
    "mail_delivery_retried",
    "onboarding_job_failed",
    "onboarding_job_retried",
    "onboarding_job_applied",
  ]) {
    assert(eventNames.has(required), "审计缺少事件：" + required);
  }
  const eventsText = JSON.stringify(events.json.events);
  for (const secret of secrets) assert(!eventsText.includes(secret), "审计出现明文敏感值");
  assert(!eventsText.includes("$argon2id$"), "审计出现密码哈希");

  const invitationList = await rootApi.req("GET", "/api/organizations/org-a/invitations");
  assert(invitationList.status === 200 && Array.isArray(invitationList.json.invitations), "读取组织邀请列表");
  for (const secret of secrets) assert(!invitationList.text.includes(secret), "邀请列表泄露敏感值");
  assert(!/token_hash|"token"/.test(invitationList.text), "邀请列表不返回令牌或哈希");
  const deliveryList = await rootApi.req("GET", "/api/onboarding/deliveries?limit=200");
  assert(deliveryList.status === 200 && Array.isArray(deliveryList.json.deliveries), "读取投递列表");
  for (const secret of secrets) assert(!deliveryList.text.includes(secret), "投递列表泄露敏感值");
  assert(!deliveryList.text.includes("token_hash"), "投递列表不含令牌哈希");

  await waitUntil(() => {
    try { return fs.readFileSync(LOG_FILE, "utf8").includes("/api/onboarding"); } catch { return false; }
  }, "服务日志已落盘", { timeoutMs: 10000 });
  const dbBytes = fs.readFileSync(ADMIN_DB);
  const keysBytes = fs.readFileSync(KEYS_DB);
  const logText = fs.readFileSync(LOG_FILE, "utf8");
  const smtpLogText = fs.existsSync(SMTP_LOG_FILE) ? fs.readFileSync(SMTP_LOG_FILE, "utf8") : "";
  for (const secret of secrets) {
    assert(!dbBytes.includes(Buffer.from(secret)), "管理库出现明文敏感值");
    assert(!keysBytes.includes(Buffer.from(secret)), "身份库出现明文敏感值");
    assert(!logText.includes(secret), "服务日志出现明文敏感值");
    assert(!smtpLogText.includes(secret), "SMTP 日志出现明文敏感值");
  }
  assert(dbBytes.includes(Buffer.from("$argon2id$")), "管理库保存 Argon2id 哈希");

  await rootUI.ctx.close();
  await publicCtx.close();

  console.log(JSON.stringify({
    ok: true,
    checks: [
      "bootstrap",
      "mail_settings",
      "mail_test_send",
      "template_preview",
      "template_save_reset",
      "template_test_send",
      "policy_enable",
      "registration_verify",
      "default_provisioning",
      "registration_enumeration",
      "login_page_entry",
      "org_invitation_create",
      "copy_link",
      "resend_invalidation",
      "invitation_revoke",
      "invite_accept_new",
      "invite_accept_existing",
      "org_admin_scope",
      "team_admin_boundary",
      "team_invite_new",
      "delivery_failure_retry",
      "provisioning_failure_retry",
      "permission_denial",
      "registration_disable",
      "audit_zero_leak",
    ],
    port: webPort,
  }));
}

try {
  browser = await chromium.launch({ channel: "chrome" });
  await main();
} finally {
  if (browser) {
    try { await browser.close(); } catch {}
  }
  for (const child of children) {
    await stopChild(child);
  }
  for (const fd of logFds) {
    try { fs.closeSync(fd); } catch {}
  }
  try { fs.rmSync(TMP, { recursive: true, force: true }); } catch {}
}
