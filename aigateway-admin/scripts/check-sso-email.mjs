// 管理面 V1.6 M17.22 浏览器回归：SSO 未提供已验证邮箱时的补录与邮箱验证闭环。
// 真实 uvicorn + 临时管理库 / 身份库 / 登记库 + 本机假 OIDC 提供商 + 本机 SMTP + Vite 预览 + Playwright。
// 覆盖：
// 1) 提供商无已验证邮箱 -> 回调不建会话，重定向 /sso/email，HttpOnly 窄路径补录 Cookie；
// 2) 补录页格式校验、发信、邮件链接验证、新账号默认开通并登录；
// 3) 验证链接单次使用，重复打开与无票据直达均失败关闭；
// 4) 补录邮箱命中已有本地账号 -> 自动绑定并登录（path=merge, email_source=user_verified）；
// 5) 提供商直接返回已验证邮箱命中已有本地账号 -> 免补录自动绑定（email_source=provider）。
// 不打印密码、一次性令牌、SMTP/邮箱密钥或客户端 secret。用法：npm run build && node scripts/check-sso-email.mjs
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
const TMP = createTempDir("agw-sso-email-");
const ADMIN_DB = path.join(TMP, "admin.db");
const KEYS_DB = path.join(TMP, "keys.db");
const REGISTRY_DB = path.join(TMP, "registry.db");
const USAGE_DB = path.join(TMP, "usage.db");
const LOG_FILE = path.join(TMP, "admin.log");
const WEB_LOG_FILE = path.join(TMP, "vite-preview.log");
const SMTP_LOG_FILE = path.join(TMP, "fake-smtp.log");
const OIDC_LOG_FILE = path.join(TMP, "fake-oidc.log");
const MAILBOX = path.join(TMP, "mailbox.jsonl");
const OIDC_PROFILE = path.join(TMP, "oidc-profile.json");
const FAKE_GATEWAY_PY = path.join(TMP, "fake-gateway.py");
const FAKE_GATEWAY = path.join(TMP, "fake-gateway");
const VITE_CONFIG = path.join(TMP, "vite.preview.config.mjs");

const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const MAIL_SECRET_KEY = "sso-email-test-mail-secret-" + crypto.randomBytes(32).toString("base64url");
const OIDC_CLIENT_SECRET = "sso-email-test-oidc-secret-" + crypto.randomBytes(18).toString("base64url");
const P_ROOT = "root sso email password 0";
const P_LOCAL = "local sso merge password 1";
const P_LOCAL2 = "local sso provider password 2";
const secrets = [MAIL_SECRET_KEY, OIDC_CLIENT_SECRET, P_ROOT, P_LOCAL, P_LOCAL2];
const verificationTokens = new Set();
const children = [];
const logFds = [];
let browser;
let BASE = "";

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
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
async function waitUntil(fn, label, { timeoutMs = 20000, intervalMs = 100 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    try {
      const value = await fn();
      if (value) return value;
    } catch (error) {
      last = error;
    }
    await delay(intervalMs);
  }
  throw new Error("等待超时：" + label + (last ? "（" + last.message + "）" : ""));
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
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT, enabled INTEGER NOT NULL, name TEXT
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
INSERT INTO organizations VALUES ('org-a','t1','internal',1,'示例组织');
INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled, models)
    VALUES ('tm-a','t1','org-a','团队 A',NULL,NULL,1,NULL);
INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled, models)
    VALUES ('p-a','t1','tm-a',NULL,'项目 A',NULL,1,NULL);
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
`;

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
report = {
    "ok": True,
    "change_id": change_id,
    "replayed": False,
    "changes": [{"op": op.get("op")} for op in doc.get("ops", []) if isinstance(op, dict)],
    "reload_required": False,
}
sys.stdout.write(json.dumps(report, ensure_ascii=False))
`;
  fs.writeFileSync(FAKE_GATEWAY_PY, source, { encoding: "utf8" });
  fs.writeFileSync(
    FAKE_GATEWAY,
    "#!/bin/sh\nexec " + "'" + PYTHON.replace(/'/g, "'\"'\"'") + "'" + " " +
      "'" + FAKE_GATEWAY_PY.replace(/'/g, "'\"'\"'") + "'" + " \"$@\"\n",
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

function oidcConfig(oidcPort) {
  const base = "http://127.0.0.1:" + oidcPort;
  return [{
    provider_id: "mock",
    display_name: "测试单点登录",
    issuer: base,
    authorization_endpoint: base + "/authorize",
    token_endpoint: base + "/token",
    jwks_uri: base + "/jwks",
    client_id: "mock-client",
    client_secret: OIDC_CLIENT_SECRET,
    scopes: ["openid", "profile", "email"],
  }];
}

function serverEnv(oidcPort) {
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
    SSO_PUBLIC_BASE_URL: BASE,
    SSO_OIDC_PROVIDERS: JSON.stringify(oidcConfig(oidcPort)),
    TRACKING_ENABLED: "0",
  };
}

function startBackend(port, oidcPort) {
  const logFd = fs.openSync(LOG_FILE, "a");
  logFds.push(logFd);
  const child = spawn(PYTHON, ["-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", String(port)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: serverEnv(oidcPort),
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
  const child = spawn(path.join(ROOT, "node_modules/.bin/vite"), [
    "preview", "--config", VITE_CONFIG, "--host", "127.0.0.1", "--port", String(port), "--strictPort",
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

function startSmtp() {
  const portFile = path.join(TMP, "smtp-port.txt");
  const logFd = fs.openSync(SMTP_LOG_FILE, "a");
  logFds.push(logFd);
  const child = spawn(PYTHON, [
    path.join(ROOT, "scripts/fake-smtp.py"),
    "--host", "127.0.0.1", "--port", "0", "--port-file", portFile, "--mailbox", MAILBOX,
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

function startFakeOidc(port) {
  const logFd = fs.openSync(OIDC_LOG_FILE, "a");
  logFds.push(logFd);
  const child = spawn(PYTHON, [
    path.join(ROOT, "scripts/fake-oidc.py"),
    "--port", String(port), "--profile-file", OIDC_PROFILE,
  ], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: process.env,
  });
  children.push(child);
  return child;
}

async function waitOidc(port) {
  await waitUntil(async () => {
    try {
      const res = await fetch("http://127.0.0.1:" + port + "/health");
      return res.ok ? true : null;
    } catch {
      return null;
    }
  }, "假 OIDC 提供商启动", { timeoutMs: 15000, intervalMs: 100 });
}

function setProfile({ subject, emailMode, email, displayName }) {
  fs.writeFileSync(OIDC_PROFILE, JSON.stringify({
    subject,
    email_mode: emailMode,
    email: email || null,
    display_name: displayName || "SSO 测试用户",
  }), { encoding: "utf8" });
}

function bootstrap(password) {
  const res = spawnSync(PYTHON, [
    "-m", "server.bootstrap_admin", "--db", ADMIN_DB, "--login-name", "root",
    "--display-name", "平台超管", "--password-stdin",
  ], {
    cwd: ROOT,
    encoding: "utf8",
    input: password + "\n",
    env: serverEnv(9),
  });
  if (res.status !== 0) throw new Error("bootstrap_admin 失败：" + (res.stderr || "").trim());
  return JSON.parse(res.stdout.trim());
}

class Client {
  constructor() {
    this.base = BASE;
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
function linkTokenFromText(text, route) {
  const source = String(text || "").replace(/&amp;/g, "&");
  const escaped = route.replace(/\//g, "\\/");
  const match = new RegExp("(https?://[^\\s\"'<>]+" + escaped + "#token=([A-Za-z0-9_\\-]+))").exec(source);
  return match ? { url: match[1], token: match[2] } : null;
}
function mailLinkFor(record, route) {
  return linkTokenFromText(record.text, route) || linkTokenFromText(record.html, route);
}
async function waitSsoMail(recipient, label) {
  const normalized = String(recipient || "").trim().toLowerCase();
  return waitUntil(() => {
    const record = readMails().find((item) => {
      if (!(item.rcpt_to || []).map((value) => String(value).toLowerCase()).includes(normalized)) return false;
      if (!String(item.subject || "").includes("验证邮箱以继续单点登录")) return false;
      const link = mailLinkFor(item, "/sso/email");
      return Boolean(link && !verificationTokens.has(link.token));
    });
    return record ? mailLinkFor(record, "/sso/email") : null;
  }, label || ("等待 SSO 邮箱验证邮件：" + recipient));
}

async function newPage() {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  return { ctx, page };
}

async function waitLoggedIn(page, expectedEmail) {
  const session = await waitUntil(async () => {
    const data = await page.evaluate(async () => {
      try {
        const res = await fetch("/api/auth/session");
        if (res.status !== 200) return null;
        return await res.json();
      } catch {
        return null;
      }
    });
    return data && data.account && data.account.email === expectedEmail ? data : null;
  }, "会话生效：" + expectedEmail);
  await page.waitForFunction(
    () => !document.querySelector("#username") && !document.body.innerText.includes("正在校验会话"),
    null,
    { timeout: 15000 },
  );
  return session;
}

async function clickSsoLogin(page) {
  await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
  const button = page.getByRole("button", { name: /使用测试单点登录登录/ });
  await button.waitFor({ timeout: 15000 });
  await button.click();
}

async function assertPendingPage(page, ctx) {
  await page.locator('[data-testid="sso-email-form"]').waitFor({ timeout: 20000 });
  const url = new URL(page.url());
  assert(url.pathname === "/sso/email" && url.search === "" && url.hash === "", "补录页 URL 不含票据或令牌");
  const cookies = await ctx.cookies();
  const pending = cookies.find((c) => c.name === "agw_sso_email");
  assert(pending && pending.value, "补录 Cookie 已写入");
  assert(pending.httpOnly === true && pending.path === "/api/auth/sso/email" && pending.sameSite === "Lax", "补录 Cookie 为 HttpOnly + Path 窄路径 + SameSite=Lax");
  assert(!cookies.some((c) => c.name === "agw_session"), "补录前不建立会话");
  return pending;
}

async function submitEmailAndOpenLink(page, ctx, email, subject, label) {
  const before = queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries").n;
  await page.locator('[data-testid="sso-email-address"]').fill(email);
  await page.locator('[data-testid="sso-email-submit"]').click();
  await page.locator('[data-testid="sso-email-sent"]').waitFor({ timeout: 15000 });
  assert((await page.locator('[data-testid="sso-email-sent"]').innerText()).toLowerCase().includes(email.toLowerCase()), "发信成功页显示目标邮箱");
  const row = queryOne(
    ADMIN_DB,
    "SELECT id, email, token_hash, send_count, consumed_at FROM admin_sso_email_requests " +
      "WHERE external_subject=" + sqlQuote(subject) + " ORDER BY rowid DESC LIMIT 1",
  );
  assert(row && row.email === email.toLowerCase() && row.send_count === 1 && row.consumed_at === null, "补录请求绑定规范化邮箱");
  assert(/^[0-9a-f]{64}$/.test(row.token_hash || ""), "验证令牌仅存 SHA-256");
  assert(queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries").n === before + 1, "发信只新增一条投递");
  const link = await waitSsoMail(email, label);
  verificationTokens.add(link.token);
  secrets.push(link.token);
  assert(link.url.startsWith(BASE + "/sso/email#token="), "验证链接固定使用服务端公开地址与 /sso/email");
  assert(!queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries WHERE last_error LIKE '%token%'").n, "投递错误不泄露令牌");
  return { row, link };
}

async function main() {
  assert(fs.existsSync(path.join(DIST, "index.html")), "缺少前端构建产物：先执行 npm run build");
  execute(ADMIN_DB, "PRAGMA journal_mode=WAL; SELECT 1;");
  execute(KEYS_DB, KEYS_SCHEMA);
  execute(REGISTRY_DB, REGISTRY_SCHEMA);
  writeFakeGateway();

  const backendPort = await getFreePort();
  const webPort = await getFreePort();
  const oidcPort = await getFreePort();
  assert(new Set([backendPort, webPort, oidcPort]).size === 3, "临时端口冲突");
  BASE = "http://127.0.0.1:" + webPort;
  writeViteConfig(backendPort);
  setProfile({ subject: "sub-new-1", emailMode: "missing", email: null });

  const smtp = startSmtp();
  const smtpPort = await waitSmtpPort(smtp.portFile);
  startFakeOidc(oidcPort);
  await waitOidc(oidcPort);
  startBackend(backendPort, oidcPort);
  await waitBackend(backendPort);
  startPreview(webPort);
  await waitPreview();

  const boot = bootstrap(P_ROOT);
  assert(boot.created === true && boot.account && boot.account.id, "bootstrap 创建首个平台超管");
  const rootApi = new Client();
  await rootApi.login("root", P_ROOT);

  // 配置邮件与自助开通策略（均走真实 API + 二次验证）。
  const mailReauth = await rootApi.reauth(P_ROOT, "mail.settings", "1");
  const mailPut = await rootApi.req("PUT", "/api/onboarding/mail", {
    enabled: true,
    host: "127.0.0.1",
    port: smtpPort,
    security: "none",
    from_address: "noreply@example.com",
    from_name: "SSO 邮件测试",
    reply_to: "support@example.com",
    public_base_url: BASE,
    site_name: "SSO 邮件测试",
    support_email: "support@example.com",
  }, { "x-reauth-token": mailReauth });
  assert(mailPut.status === 200 && mailPut.json.enabled === true, "启用系统邮件：" + mailPut.status);

  const policyReauth = await rootApi.reauth(P_ROOT, "onboarding.policy", "1");
  const policyPut = await rootApi.req("PUT", "/api/onboarding/policy", {
    self_registration_enabled: true,
    allowed_email_domains: ["example.com"],
    default_account_kind: "internal",
    default_role: "internal_member",
    default_organization_id: "org-a",
    default_org_role: "org_member",
    default_team_id: "tm-a",
    default_team_role: "user",
    default_project_id: "p-a",
    default_models: ["m-one"],
  }, { "x-reauth-token": policyReauth });
  assert(policyPut.status === 200 && policyPut.json.self_registration_enabled === true, "启用自助开通策略：" + policyPut.status);

  // 夹具：已有本地账号（用于验证补录邮箱合并与提供商已验证邮箱自动合并）。
  async function createLocalAccount(loginName, password, email) {
    const accountBody = { login_name: loginName, kind: "internal", display_name: loginName, role: "internal_readonly" };
    const created = await requestWithConfirm(rootApi, "account_create", loginName, accountBody, "/api/auth/accounts", accountBody);
    assert(created.status === 200 && created.json?.account?.id && created.json?.invite?.token, "创建本地账号：" + loginName);
    const c = new Client();
    const accepted = await c.req("POST", "/api/auth/invite/accept", { token: created.json.invite.token, password });
    assert(accepted.status === 200 && accepted.json?.activated === true, "激活本地账号：" + loginName);
    const emailReauth = await rootApi.reauth(P_ROOT, "account.email", created.json.account.id);
    const setEmail = await rootApi.req(
      "PUT",
      "/api/auth/accounts/" + encodeURIComponent(created.json.account.id) + "/email",
      { email, verified: true },
      { "x-reauth-token": emailReauth },
    );
    assert(setEmail.status === 200 && setEmail.json?.account?.email === email, "设置本地账号邮箱：" + loginName);
    return created.json.account.id;
  }
  const mergeAccountId = await createLocalAccount("localmerge", P_LOCAL, "merge@example.com");
  const providerAccountId = await createLocalAccount("providerlocal", P_LOCAL2, "provider@example.com");

  // ── 1. 提供商未提供已验证邮箱：补录页 -> 发信 -> 验证 -> 新账号默认开通 ──
  const sso1 = await newPage();
  await clickSsoLogin(sso1.page);
  const pendingCookie1 = await assertPendingPage(sso1.page, sso1.ctx);
  const pendingRow1 = queryOne(
    ADMIN_DB,
    "SELECT * FROM admin_sso_email_requests WHERE external_subject='sub-new-1' ORDER BY rowid DESC LIMIT 1",
  );
  assert(pendingRow1 && pendingRow1.email === null && pendingRow1.token_hash === null, "补录请求初始未绑定邮箱");
  assert(/^[0-9a-f]{64}$/.test(pendingRow1.ticket_hash || ""), "补录票据仅存哈希");
  assert(!fs.readFileSync(ADMIN_DB).includes(Buffer.from(pendingCookie1.value)), "管理库不含补录票据明文");

  // 客户端邮箱格式校验：不触发请求、不新增投递。
  const deliveriesBefore = queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries").n;
  await sso1.page.locator('[data-testid="sso-email-address"]').fill("a@b");
  await sso1.page.locator('[data-testid="sso-email-submit"]').click();
  await sso1.page.locator('[data-testid="sso-email-inline-error"]').waitFor({ timeout: 5000 });
  assert((await sso1.page.locator('[data-testid="sso-email-inline-error"]').innerText()).includes("邮箱格式无效"), "补录页前端校验邮箱格式");
  assert(queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries").n === deliveriesBefore, "非法邮箱不发信");

  const flow1 = await submitEmailAndOpenLink(
    sso1.page, sso1.ctx, "new-sso@example.com", "sub-new-1", "新账号验证邮件",
  );
  const link1 = flow1.link;
  await waitUntil(
    () => queryOne(ADMIN_DB, "SELECT status FROM admin_mail_deliveries WHERE related_kind='sso_email_request' AND related_id=" + sqlQuote(flow1.row.id) + " ORDER BY rowid DESC LIMIT 1")?.status === "sent",
    "新账号验证邮件投递成功",
  );

  const verify1 = await newPage();
  await verify1.page.goto(link1.url, { waitUntil: "domcontentloaded" });
  const session1 = await waitLoggedIn(verify1.page, "new-sso@example.com");
  assert(session1.account.role === "internal_member" && session1.via === "sso", "验证后以 SSO 会话登录");
  const bound1 = queryOne(
    ADMIN_DB,
    "SELECT account_id, email_at_provider, verified_at FROM admin_account_identities WHERE provider='mock' AND external_subject='sub-new-1'",
  );
  assert(bound1 && bound1.account_id === session1.account.id && bound1.email_at_provider === "new-sso@example.com" && bound1.verified_at, "SSO 身份绑定到新账号");
  const consumed1 = queryOne(ADMIN_DB, "SELECT consumed_at, attempts FROM admin_sso_email_requests WHERE id=" + sqlQuote(flow1.row.id));
  assert(consumed1.consumed_at !== null && consumed1.attempts === 1, "验证令牌已消费");
  const job1 = queryOne(ADMIN_DB, "SELECT status FROM admin_onboarding_jobs WHERE source_id='sso:mock:sub-new-1' ORDER BY rowid DESC LIMIT 1");
  assert(job1 && job1.status === "applied", "默认开通任务已应用");
  assert(queryOne(KEYS_DB, "SELECT COUNT(*) AS n FROM organization_memberships WHERE user_id=" + sqlQuote(session1.account.id)).n === 1, "身份库组织成员关系已写入");

  // 验证链接单次使用：重复打开失败关闭。
  const reuse = await newPage();
  await reuse.page.goto(link1.url, { waitUntil: "domcontentloaded" });
  await reuse.page.locator('[data-testid="sso-email-error"]').waitFor({ timeout: 15000 });
  assert((await reuse.page.locator('[data-testid="sso-email-error"]').innerText()).includes("已使用"), "复用验证链接提示已使用");
  const reuseCookies = await reuse.ctx.cookies();
  assert(!reuseCookies.some((c) => c.name === "agw_session"), "复用链接不建立会话");
  const reuseSession = await reuse.page.evaluate(async () => (await fetch("/api/auth/session")).status);
  assert(reuseSession === 401, "复用链接会话接口仍为 401");
  await reuse.ctx.close();

  // 无补录票据直接访问 /sso/email：失败关闭并引导回登录页。
  const direct = await newPage();
  await direct.page.goto(BASE + "/sso/email", { waitUntil: "domcontentloaded" });
  await direct.page.locator('[data-testid="sso-email-error"]').waitFor({ timeout: 15000 });
  assert((await direct.page.locator('[data-testid="sso-email-error"]').innerText()).includes("验证请求无效"), "无票据访问补录页失败关闭");
  assert((await direct.page.getByRole("link", { name: /返回登录页重新发起单点登录/ }).count()) === 1, "补录失败页提供重新登录入口");
  await direct.ctx.close();

  // ── 2. 补录邮箱命中已有本地账号：验证后自动合并并登录 ──────────────
  setProfile({ subject: "sub-merge-1", emailMode: "missing", email: null, displayName: "Local Merge" });
  const sso2 = await newPage();
  await clickSsoLogin(sso2.page);
  await assertPendingPage(sso2.page, sso2.ctx);
  const flow2 = await submitEmailAndOpenLink(
    sso2.page, sso2.ctx, "Merge@Example.com", "sub-merge-1", "已有账号合并验证邮件",
  );
  const verify2 = await newPage();
  await verify2.page.goto(flow2.link.url, { waitUntil: "domcontentloaded" });
  const session2 = await waitLoggedIn(verify2.page, "merge@example.com");
  assert(session2.account.id === mergeAccountId, "补录邮箱登录到已有本地账号");
  const bound2 = queryOne(
    ADMIN_DB,
    "SELECT account_id, verified_at FROM admin_account_identities WHERE provider='mock' AND external_subject='sub-merge-1'",
  );
  assert(bound2 && bound2.account_id === mergeAccountId && bound2.verified_at, "外部身份已合并绑定到已有账号");
  const mergeSuccess = queryOne(
    ADMIN_DB,
    "SELECT detail FROM admin_auth_events WHERE event='sso_login_success' " +
      "AND detail LIKE '%\"path\": \"merge\"%' AND detail LIKE '%\"email_source\": \"user_verified\"%' " +
      "ORDER BY rowid DESC LIMIT 1",
  );
  assert(mergeSuccess && JSON.parse(mergeSuccess.detail).email_source === "user_verified", "合并登录审计记录 email_source=user_verified");
  const localLogin = await new Client().req("POST", "/api/auth/login", { username: "localmerge", password: P_LOCAL });
  assert(localLogin.status === 200 && localLogin.json?.account?.email === "merge@example.com", "合并后本地密码登录仍可用");
  assert(!queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_accounts WHERE email='merge@example.com'").n || queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_accounts WHERE email='merge@example.com'").n === 1, "合并不创建重复账号");

  // ── 3. 提供商直接返回已验证邮箱：免补录自动合并已有账号 ──────────────
  setProfile({ subject: "sub-merge-provider", emailMode: "verified", email: "provider@example.com", displayName: "Provider Merge" });
  const sso3 = await newPage();
  await clickSsoLogin(sso3.page);
  const session3 = await waitLoggedIn(sso3.page, "provider@example.com");
  assert(session3.account.id === providerAccountId, "提供商已验证邮箱直接登录到已有账号");
  const finalUrl3 = new URL(sso3.page.url());
  assert(finalUrl3.pathname !== "/sso/email", "提供商已验证邮箱不进入补录页");
  const bound3 = queryOne(
    ADMIN_DB,
    "SELECT account_id FROM admin_account_identities WHERE provider='mock' AND external_subject='sub-merge-provider'",
  );
  assert(bound3 && bound3.account_id === providerAccountId, "提供商已验证邮箱自动绑定外部身份");
  assert(queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_sso_email_requests WHERE external_subject='sub-merge-provider'").n === 0, "自动合并不创建补录请求");
  const mergeProviderEvent = queryOne(
    ADMIN_DB,
    "SELECT detail FROM admin_auth_events WHERE event='sso_login_success' " +
      "AND detail LIKE '%\"path\": \"merge\"%' AND detail LIKE '%\"email_source\": \"provider\"%' " +
      "ORDER BY rowid DESC LIMIT 1",
  );
  assert(mergeProviderEvent && JSON.parse(mergeProviderEvent.detail).merge_method === "email", "自动合并审计 merge_method=email");

  // ── 4. 审计、零明文与投递收尾 ───────────────────────────────────
  await waitUntil(
    () => queryOne(ADMIN_DB, "SELECT COUNT(*) AS n FROM admin_mail_deliveries WHERE status IN ('pending','sending')").n === 0,
    "等待邮件投递结束",
  );
  const eventsResp = await rootApi.req("GET", "/api/auth/events?limit=500");
  assert(eventsResp.status === 200 && Array.isArray(eventsResp.json?.events), "读取认证审计");
  const eventNames = new Set(eventsResp.json.events.map((e) => e.event));
  for (const required of ["sso_email_required", "sso_email_verification_sent", "identity_bind", "sso_login_success"]) {
    assert(eventNames.has(required), "审计缺少事件：" + required);
  }
  const eventText = JSON.stringify(eventsResp.json.events);
  for (const secret of secrets) assert(!eventText.includes(secret), "审计出现明文令牌/密码/secret");
  const ssoEvents = eventsResp.json.events.filter((event) => {
    const name = String(event.event || "");
    const method = String(event.method || "");
    return method === "sso" || name.startsWith("sso_") || name === "identity_bind" || name === "identity_unbind";
  });
  assert(ssoEvents.length >= 6, "存在 SSO 相关审计事件");
  const ssoEventText = JSON.stringify(ssoEvents);
  for (const subject of ["sub-new-1", "sub-merge-1", "sub-merge-provider"]) {
    assert(!ssoEventText.includes(subject), "SSO 审计出现原始外部 subject");
  }
  for (const event of ssoEvents) {
    const detailText = JSON.stringify(event.detail || {});
    for (const email of ["new-sso@example.com", "merge@example.com", "provider@example.com"]) {
      assert(!detailText.includes(email), "SSO 审计 detail 出现原始邮箱");
    }
    assert(!/token|ticket/i.test(detailText), "SSO 审计 detail 出现令牌/票据字段");
  }

  const deliveryList = await rootApi.req("GET", "/api/onboarding/deliveries?limit=200");
  assert(deliveryList.status === 200 && Array.isArray(deliveryList.json?.deliveries), "读取投递列表");
  for (const secret of secrets) assert(!deliveryList.text.includes(secret), "投递列表泄露令牌/密码/secret");
  assert(!deliveryList.text.includes("token_hash"), "投递列表不返回令牌哈希");

  const dbBytes = fs.readFileSync(ADMIN_DB);
  const keysBytes = fs.readFileSync(KEYS_DB);
  const logText = fs.existsSync(LOG_FILE) ? fs.readFileSync(LOG_FILE, "utf8") : "";
  const smtpLogText = fs.existsSync(SMTP_LOG_FILE) ? fs.readFileSync(SMTP_LOG_FILE, "utf8") : "";
  const oidcLogText = fs.existsSync(OIDC_LOG_FILE) ? fs.readFileSync(OIDC_LOG_FILE, "utf8") : "";
  for (const secret of secrets) {
    assert(!dbBytes.includes(Buffer.from(secret)), "管理库出现明文令牌/密码/secret");
    assert(!keysBytes.includes(Buffer.from(secret)), "身份库出现明文敏感值");
    assert(!logText.includes(secret), "服务日志出现明文敏感值");
    assert(!smtpLogText.includes(secret), "SMTP 日志出现明文敏感值");
    assert(!oidcLogText.includes(secret), "OIDC 日志出现明文敏感值");
  }
  assert(!dbBytes.includes(Buffer.from(pendingCookie1.value)), "管理库出现补录票据明文");
  assert(dbBytes.includes(Buffer.from("$argon2id$")), "管理库保存 Argon2id 密码哈希");

  await Promise.all([sso1, verify1, sso2, verify2, sso3].map(({ ctx }) => ctx.close()));
  console.log(JSON.stringify({
    ok: true,
    checks: [
      "bootstrap",
      "mail_settings",
      "policy_enable",
      "pending_cookie_and_no_session",
      "email_format_validation",
      "sso_email_verification_and_provision",
      "single_use_token_and_direct_page",
      "user_verified_email_merge_existing_account",
      "provider_verified_email_auto_merge",
      "audit_and_zero_plaintext",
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
