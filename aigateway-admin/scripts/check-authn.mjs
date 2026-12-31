// 管理面身份认证端到端回归（V1.0）：真实 uvicorn 进程 + 临时 ADMIN_DB + 真实 HTTP。
// 覆盖账号/邀请激活/登录/限流/会话（默认单会话、空闲 30 分钟、最长 12 小时）/改密/强制改密/
// 管理员重置/初始管理员 CLI/审计/POST 日志零泄露/管理库失败关闭/旧共享口令不再可用；
// 最后用 Playwright 验登录页（无共享口令入口）、新模型导航（账号页已并入用户详情）与退出。
// 不打印任何口令、会话 Cookie 或邀请令牌明文。用法：npm run build && node scripts/check-authn.mjs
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
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
const TMP = createTempDir("agw-authn-");
const ADMIN_DB = path.join(TMP, "admin.db");
const BAD_DB = path.join(TMP, "bad-admin-db"); // 目录，不能作为 SQLite 打开
fs.mkdirSync(BAD_DB, { recursive: true });
const LOG_FILE = path.join(TMP, "admin.log");
const PORT = await allocatePort();
const BAD_PORT = await allocatePort();
const MULTI_PORT = await allocatePort();
const RL_PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const children = [];
const secrets = []; // 不得出现在 DB / 日志 / 审计里的明文
const sessionSecrets = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const logFd = fs.openSync(LOG_FILE, "a");

function startServer(port, extraEnv) {
  const child = spawn(PYTHON, ["-m", "uvicorn", "server.main:app", "--port", String(port)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      SESSION_IDLE_TTL_SECONDS: "",
      SESSION_MAX_TTL_SECONDS: "",
      MAX_SESSIONS_PER_ACCOUNT: "",
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: unreachableUrl(),
      ADMIN_DB,
      ...extraEnv,
    },
  });
  children.push(child);
  return child;
}

async function waitHealth(port, expectReady = true) {
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch("http://127.0.0.1:" + port + "/api/health");
      if (r.ok) {
        const body = await r.json();
        if (!expectReady || body.admin_db_ready === true) return body;
      }
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来：" + port);
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

function bootstrap(args, input) {
  const res = spawnSync(
    PYTHON,
    ["-m", "server.bootstrap_admin", ...args],
    { cwd: ROOT, encoding: "utf8", input }
  );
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
    const res = await fetch(this.base + p, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    const setCookies = typeof res.headers.getSetCookie === "function" ? res.headers.getSetCookie() : [res.headers.get("set-cookie")].filter(Boolean);
    for (const h of setCookies) {
      const m = /agw_session=([^;]*)/.exec(h);
      if (m) {
        if (m[1]) {
          this.cookie = "agw_session=" + m[1];
          if (!sessionSecrets.includes(m[1])) sessionSecrets.push(m[1]);
        } else {
          this.cookie = "";
        }
      }
    }
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch {}
    return { status: res.status, json, text, headers: res.headers };
  }
}

const admin = new Client();

try {
  startServer(PORT);
  const health = await waitHealth(PORT);
  assert(health.admin_db_ready === true && !("legacy_login_available" in health), "health 字段");
  assert(health.session_idle_ttl_seconds === 1800 && health.session_max_ttl_seconds === 43200, "会话默认时长 30 分钟 / 12 小时");
  assert(health.max_sessions_per_account === 1, "单账号默认 1 个会话");

  // ── 1. 首个管理员初始化（本机 CLI）与旧共享口令移除 ──
  const rootInvite = bootstrap(["--db", ADMIN_DB, "--login-name", "root", "--display-name", "平台超管"]);
  assert(rootInvite.created === true && rootInvite.invite && rootInvite.invite.link.startsWith("/accept-invite#token="), "bootstrap 输出一次性邀请链接");
  secrets.push(rootInvite.invite.token);
  const rootAgain = bootstrap(["--db", ADMIN_DB, "--login-name", "ROOT"]);
  assert(rootAgain.existing === true && rootAgain.account.id === rootInvite.account.id, "bootstrap 对已有账号只返回现状");
  const P_ROOT = "root long password 0";
  secrets.push(P_ROOT);
  let r = await new Client().req("POST", "/api/auth/invite/accept", { token: rootInvite.invite.token, password: P_ROOT });
  assert(r.status === 200 && r.json.activated === true, "首个管理员设密激活");
  r = await admin.req("POST", "/api/auth/login", { username: "root", password: P_ROOT });
  assert(r.status === 200 && r.json.account.login_name === "root" && r.json.account.kind === "internal", "首个管理员登录");
  r = await admin.req("GET", "/api/auth/session");
  assert(r.status === 200 && r.json.account.login_name === "root", "首个管理员 session");
  r = await new Client().req("POST", "/api/auth/login", { token: "legacy-shared-token-not-accepted" });
  assert(r.status === 400 && r.json.error === "invalid_parameters", "登录接口不再接受共享口令 token");

  // ── 2. 创建账号 + 邀请激活 ──────────────────────────
  const aliceBody = { login_name: "alice", kind: "internal", display_name: "Alice" };
  const createAlice = await requestWithConfirm(admin, "account_create", "alice", aliceBody, "/api/auth/accounts", aliceBody);
  assert(createAlice.status === 200, "创建 alice");
  const aliceAcc = createAlice.json.account;
  const aliceInvite = createAlice.json.invite;
  assert(aliceInvite && aliceInvite.link.startsWith("/accept-invite#token="), "邀请链接走片段，不带查询串");
  assert(!createAlice.text.includes("password_hash"), "创建响应不含哈希字段");
  secrets.push(aliceInvite.token);
  const bobBody = { login_name: "Bob", kind: "external", display_name: "Bob 外部" };
  const createBob = await requestWithConfirm(admin, "account_create", "Bob", bobBody, "/api/auth/accounts", bobBody);
  assert(createBob.status === 200 && createBob.json.account.status === "invited", "创建外部账号 Bob");
  const bobAcc = createBob.json.account;
  const bobInvite = createBob.json.invite;
  secrets.push(bobInvite.token);
  const dupBody = { login_name: "ALICE", kind: "internal" };
  const dup = await requestWithConfirm(admin, "account_create", "ALICE", dupBody, "/api/auth/accounts", dupBody);
  assert(dup.status === 409, "登录名大小写重复被拒");

  r = await admin.req("GET", "/api/auth/accounts");
  assert(r.status === 200 && r.json.accounts.length === 3, "账号列表 3 条（root + alice + bob）");
  assert(!r.text.includes("password_hash"), "列表不含 hash");
  for (const acc of r.json.accounts) {
    for (const k of Object.keys(acc)) assert(!(k === "password_hash" || /hash|token/i.test(k)), "账号字段无敏感列: " + k);
  }

  // 邀请查询：POST body（不把 token 放 URL），无效/有效
  r = await admin.req("POST", "/api/auth/invite/info", { token: aliceInvite.token });
  assert(r.status === 200 && r.json.valid === true && r.json.login_name === "alice", "邀请有效");
  r = await admin.req("POST", "/api/auth/invite/info", { token: "bogus-token" });
  assert(r.status === 200 && r.json.valid === false, "无效邀请");

  // 短密码被策略拒绝
  const P_ALICE = "alice long password 1";
  const P_BOB = "bob long password 2";
  const P_TEMP = "temp long password 3";
  const P_NEW_ALICE = "alice newer password 4";
  const P_NEW_BOB = "bob newer password 5";
  secrets.push(P_ALICE, P_BOB, P_TEMP, P_NEW_ALICE, P_NEW_BOB);
  r = await new Client().req("POST", "/api/auth/invite/accept", { token: aliceInvite.token, password: "short" });
  assert(r.status === 400 && r.json.error === "password_policy", "短密码被拒");
  const aliceActivate = new Client();
  r = await aliceActivate.req("POST", "/api/auth/invite/accept", { token: aliceInvite.token, password: P_ALICE });
  assert(r.status === 200 && r.json.activated === true, "alice 激活");
  r = await aliceActivate.req("GET", "/api/auth/session");
  assert(r.status === 200 && r.json.account.login_name === "alice" && r.json.via === "password", "邀请接受后自动签发会话");
  r = await new Client().req("POST", "/api/auth/invite/accept", { token: aliceInvite.token, password: "another long password 9" });
  assert(r.status === 400 && r.json.error === "invite_used", "邀请单次使用");
  r = await new Client().req("POST", "/api/auth/invite/accept", { token: bobInvite.token, password: P_BOB });
  assert(r.status === 200, "bob 激活");

  // 过期邀请 + 重发使旧邀请失效
  const carolBody = { login_name: "carol", kind: "internal" };
  const createCarol = await requestWithConfirm(admin, "account_create", "carol", carolBody, "/api/auth/accounts", carolBody);
  const carolAcc = createCarol.json.account;
  const carolInv = createCarol.json.invite;
  secrets.push(carolInv.token);
  execFileSync("sqlite3", [ADMIN_DB, "UPDATE admin_invitations SET expires_at=1 WHERE account_id='" + carolAcc.id + "';"]);
  r = await admin.req("POST", "/api/auth/invite/info", { token: carolInv.token });
  assert(r.status === 200 && r.json.valid === false && r.json.reason === "expired", "过期邀请标记");
  r = await new Client().req("POST", "/api/auth/invite/accept", { token: carolInv.token, password: "carol long password 6" });
  assert(r.status === 400 && r.json.error === "invite_expired", "过期邀请拒绝");
  const re = await requestWithConfirm(admin, "account_invite", carolAcc.id, {}, "/api/auth/accounts/" + carolAcc.id + "/invite");
  assert(re.status === 200 && re.json.invite.token, "重发邀请");
  secrets.push(re.json.invite.token);
  r = await admin.req("POST", "/api/auth/invite/info", { token: carolInv.token });
  assert(r.json.valid === false, "旧邀请失效");

  // 并发接受同一邀请只成功一次
  const daveBody = { login_name: "dave", kind: "internal" };
  const createDave = await requestWithConfirm(admin, "account_create", "dave", daveBody, "/api/auth/accounts", daveBody);
  const daveInv = createDave.json.invite;
  secrets.push(daveInv.token);
  const [d1, d2] = await Promise.all([
    new Client().req("POST", "/api/auth/invite/accept", { token: daveInv.token, password: "dave long password 7" }).catch(() => null),
    new Client().req("POST", "/api/auth/invite/accept", { token: daveInv.token, password: "dave long password 8" }).catch(() => null),
  ]);
  const codes = [d1.status, d2.status].sort();
  assert(codes[0] === 200 && codes[1] === 400, "并发邀请只成功一次: " + codes.join(","));

  // ── 3. 登录、统一错误与限流 ────────────────────────
  const alice = new Client();
  r = await alice.req("POST", "/api/auth/login", { username: "alice", password: P_ALICE });
  assert(r.status === 200 && r.json.account.login_name === "alice", "alice 登录");
  assert(r.json.ttl === 43200 && r.json.idle_ttl === 1800, "登录返回默认会话时长");
  assert(!r.text.includes(P_ALICE) && !r.text.includes("$argon2id$"), "登录响应无口令/哈希");
  r = await alice.req("GET", "/api/auth/session");
  assert(r.status === 200 && r.json.account.login_name === "alice" && r.json.account.must_change_password === false, "alice session");

  const wrongPwd = await new Client().req("POST", "/api/auth/login", { username: "alice", password: "wrong password xxxxx" });
  const unknown = await new Client().req("POST", "/api/auth/login", { username: "no-such-user", password: "wrong password xxxxx" });
  assert(wrongPwd.status === 401 && unknown.status === 401, "错误与不存在都是 401");
  assert(wrongPwd.json.error === unknown.json.error && wrongPwd.json.message === unknown.json.message, "统一错误文案");

  // 登录限流在独立实例上验证（避免其他失败用例污染同一来源 IP 的计数）
  startServer(RL_PORT, { ADMIN_DB: path.join(TMP, "admin-rl.db") });
  await waitHealth(RL_PORT);
  const rl = new Client("http://127.0.0.1:" + RL_PORT);
  for (let i = 0; i < 10; i++) {
    r = await rl.req("POST", "/api/auth/login", { username: "ratelimit-target", password: "x".repeat(16) });
    assert(r.status === 401, "第 " + (i + 1) + " 次失败应是 401");
  }
  r = await rl.req("POST", "/api/auth/login", { username: "ratelimit-target", password: "x".repeat(16) });
  assert(r.status === 429 && Number(r.headers.get("retry-after")) > 0, "第 11 次被限流 429");
  r = await rl.req("POST", "/api/auth/login", { username: "someone-else", password: "x".repeat(16) });
  assert(r.status === 401, "同 IP 另一账号不被单账号封禁连累");

  // ── 4. 会话：默认单会话（新登录挤旧）与多会话管理 ────
  const alice2 = new Client();
  r = await alice2.req("POST", "/api/auth/login", { username: "alice", password: P_ALICE });
  assert(r.status === 200, "第二会话登录（默认挤掉旧会话）");
  r = await alice.req("GET", "/api/auth/session");
  assert(r.status === 401, "新登录挤掉旧会话");
  r = await alice2.req("GET", "/api/auth/sessions");
  assert(r.status === 200 && r.json.sessions.length === 1, "默认单账号只保留 1 个会话");
  r = await alice2.req("POST", "/api/auth/logout");
  assert(r.status === 200, "默认单会话退出");

  startServer(MULTI_PORT, { ADMIN_DB, MAX_SESSIONS_PER_ACCOUNT: "3" });
  await waitHealth(MULTI_PORT);
  const MULTI_BASE = "http://127.0.0.1:" + MULTI_PORT;
  const m1 = new Client(MULTI_BASE);
  const m2 = new Client(MULTI_BASE);
  r = await m1.req("POST", "/api/auth/login", { username: "alice", password: P_ALICE });
  assert(r.status === 200, "多会话实例登录 1");
  r = await m2.req("POST", "/api/auth/login", { username: "alice", password: P_ALICE });
  assert(r.status === 200, "多会话实例登录 2");
  r = await m1.req("GET", "/api/auth/sessions");
  assert(r.status === 200 && r.json.sessions.length === 2, "多会话实例两个会话");
  assert(r.json.sessions.filter((s) => s.is_current).length === 1, "一个当前会话");
  const other = r.json.sessions.find((s) => !s.is_current);
  r = await m1.req("DELETE", "/api/auth/sessions/" + other.id);
  assert(r.status === 200 && r.json.revoked === true, "踢出其他会话");
  r = await m2.req("GET", "/api/auth/session");
  assert(r.status === 401, "被踢会话立即 401");

  // 改密：保留当前、撤销其他
  const m3 = new Client(MULTI_BASE);
  r = await m3.req("POST", "/api/auth/login", { username: "alice", password: P_ALICE });
  assert(r.status === 200, "多会话实例登录 3");
  r = await m1.req("POST", "/api/auth/password/change", { current_password: P_ALICE, new_password: P_NEW_ALICE });
  assert(r.status === 200 && r.json.must_change_password === false, "alice 改密");
  r = await m3.req("GET", "/api/auth/session");
  assert(r.status === 401, "改密撤销其他会话");
  r = await m1.req("GET", "/api/auth/session");
  assert(r.status === 200, "改密保留当前会话");
  r = await new Client(MULTI_BASE).req("POST", "/api/auth/login", { username: "alice", password: P_ALICE });
  assert(r.status === 401, "旧密码登录失败");
  r = await m1.req("POST", "/api/auth/password/change", { current_password: "wrong-old-password", new_password: "another long password 9" });
  assert(r.status === 400 && r.json.error === "current_password_invalid", "改密错误当前密码被拒");
  r = await m1.req("POST", "/api/auth/password/change", { current_password: P_NEW_ALICE, new_password: P_NEW_ALICE });
  assert(r.status === 400 && r.json.error === "password_same", "新旧相同被拒");

  // ── 5. 管理员重置密码（再认证）+ 强制改密 + 停用 ────
  const bob = new Client();
  r = await bob.req("POST", "/api/auth/login", { username: "bob", password: P_BOB });
  assert(r.status === 200, "bob 登录");
  r = await requestWithConfirm(admin, "account_reset_password", bobAcc.id, { admin_password: "wrong-admin-pass", new_password: P_TEMP }, "/api/auth/accounts/" + bobAcc.id + "/reset-password", { admin_password: "wrong-admin-pass", new_password: P_TEMP });
  assert(r.status === 403 && r.json.error === "admin_password_invalid", "重置需管理员再认证");
  r = await requestWithConfirm(admin, "account_reset_password", bobAcc.id, { admin_password: P_ROOT, new_password: P_TEMP }, "/api/auth/accounts/" + bobAcc.id + "/reset-password", { admin_password: P_ROOT, new_password: P_TEMP });
  assert(r.status === 200 && r.json.account.must_change_password === true, "管理员重置密码");
  r = await bob.req("GET", "/api/auth/session");
  assert(r.status === 401, "重置撤销目标全部会话");
  r = await bob.req("POST", "/api/auth/login", { username: "bob", password: P_TEMP });
  assert(r.status === 200 && r.json.account.must_change_password === true, "bob 临时密码登录");
  r = await bob.req("GET", "/api/keys");
  assert(r.status === 403 && r.json.error === "must_change_password", "强制改密拦截业务接口");
  r = await bob.req("GET", "/api/auth/sessions");
  assert(r.status === 200, "强制改密仍可查自己会话");
  r = await bob.req("POST", "/api/auth/password/change", { current_password: P_TEMP, new_password: P_NEW_BOB });
  assert(r.status === 200, "bob 强制改密成功");
  r = await bob.req("GET", "/api/auth/session");
  assert(r.status === 200 && r.json.account.login_name === "Bob", "改密后可查自己");
  r = await bob.req("GET", "/api/keys");
  assert(r.status === 403 && r.json.error === "forbidden", "外部账号 V1.0 无业务动作，默认拒绝");

  // 停用立即失效；启用恢复
  r = await requestWithConfirm(admin, "account_disable", aliceAcc.id, {}, "/api/auth/accounts/" + aliceAcc.id + "/disable");
  assert(r.status === 200 && r.json.account.status === "disabled", "停用 alice");
  r = await m1.req("GET", "/api/auth/session");
  assert(r.status === 401, "停用后旧会话立即 401");
  r = await new Client().req("POST", "/api/auth/login", { username: "alice", password: P_NEW_ALICE });
  assert(r.status === 401 && r.json.error === "invalid_credentials", "停用账号拒绝登录");
  r = await requestWithConfirm(admin, "account_enable", aliceAcc.id, {}, "/api/auth/accounts/" + aliceAcc.id + "/enable");
  assert(r.status === 200 && r.json.account.status === "active", "启用 alice");
  const alice4 = new Client();
  r = await alice4.req("POST", "/api/auth/login", { username: "alice", password: P_NEW_ALICE });
  assert(r.status === 200, "启用后登录恢复");
  r = await m1.req("GET", "/api/auth/session");
  assert(r.status === 401, "旧会话被撤销后不随启用恢复");

  // 退出：服务端撤销当前会话
  r = await alice4.req("POST", "/api/auth/logout");
  assert(r.status === 200 && r.json.authenticated === false, "退出登录");
  r = await alice4.req("GET", "/api/auth/session");
  assert(r.status === 401, "退出后当前会话失效");

  // 空闲 30 分钟与最长 12 小时过期（用 sqlite 改时间，不等待）
  const idleClient = new Client();
  r = await idleClient.req("POST", "/api/auth/login", { username: "alice", password: P_NEW_ALICE });
  assert(r.status === 200, "空闲测试登录");
  execFileSync("sqlite3", [ADMIN_DB, "UPDATE admin_sessions SET last_seen_at = CAST(strftime('%s','now') AS INTEGER) - 3600 WHERE account_id='" + aliceAcc.id + "' AND revoked_at IS NULL;"]);
  r = await idleClient.req("GET", "/api/auth/session");
  assert(r.status === 401, "空闲超过 30 分钟会话失效");
  const maxClient = new Client();
  r = await maxClient.req("POST", "/api/auth/login", { username: "alice", password: P_NEW_ALICE });
  assert(r.status === 200, "最长有效期测试登录");
  execFileSync("sqlite3", [ADMIN_DB, "UPDATE admin_sessions SET expires_at=1 WHERE account_id='" + aliceAcc.id + "' AND revoked_at IS NULL;"]);
  r = await maxClient.req("GET", "/api/auth/session");
  assert(r.status === 401, "超过最长 12 小时会话失效");

  // ── 6. 审计与零泄露 ─────────────────────────────────
  r = await admin.req("GET", "/api/auth/events?limit=200");
  assert(r.status === 200 && r.json.events.length > 0, "审计事件列表");
  const names = new Set(r.json.events.map((e) => e.event));
  for (const required of ["login_success", "login_failed", "account_created", "invite_issued", "invite_accepted", "password_changed", "password_reset", "account_disabled", "session_revoked", "logout"]) {
    assert(names.has(required), "审计缺少事件：" + required);
  }
  const eventsText = JSON.stringify(r.json.events);
  for (const secret of secrets) assert(!eventsText.includes(secret), "审计泄露了明文");
  assert(!eventsText.includes("$argon2id$"), "审计泄露了哈希");

  // 管理库不可用：账号接口 503 失败关闭
  startServer(BAD_PORT, { ADMIN_DB: BAD_DB });
  const badHealth = await waitHealth(BAD_PORT, false);
  assert(badHealth.admin_db_ready === false, "坏管理库 health 标记");
  const badClient = new Client("http://127.0.0.1:" + BAD_PORT);
  r = await badClient.req("POST", "/api/auth/login", { username: "alice", password: P_NEW_ALICE });
  assert(r.status === 503 && r.json.error === "admin_db_unavailable", "坏管理库账号登录 503");

  // 日志 / 数据库零明文检索
  await sleep(300);
  const dbBytes = fs.readFileSync(ADMIN_DB);
  const logText = fs.readFileSync(LOG_FILE, "utf8");
  for (const secret of secrets) {
    assert(!dbBytes.includes(Buffer.from(secret)), "数据库出现明文敏感值");
    assert(!logText.includes(secret), "服务日志出现明文敏感值");
  }
  for (const s of sessionSecrets) {
    assert(!dbBytes.includes(Buffer.from(s)), "数据库出现明文会话凭据");
    assert(!logText.includes(s), "日志出现明文会话凭据");
  }
  assert(dbBytes.includes(Buffer.from("$argon2id$")), "数据库应有 Argon2id 哈希");
  assert(logText.includes("/api/auth/login"), "服务日志有记录（确认日志捕获本身有效）");

  // ── 7. 前端：真实页面登录 / 账号页 / 退出 ───────────
  const browser = await chromium.launch({ channel: "chrome" });
  try {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    await page.goto(BASE + "/", { waitUntil: "networkidle" });
    await page.waitForTimeout(500);
    const loginText = await page.evaluate(() => document.body.innerText);
    assert(loginText.includes("登录名"), "登录页显示登录名");
    assert(!loginText.includes("共享口令") && !loginText.includes("ADMIN_TOKEN"), "登录页无共享口令入口");
    await page.locator("#username").fill("root");
    await page.locator("#password").fill(P_ROOT);
    await page.getByRole("button", { name: "登录", exact: true }).click();
    await page.getByText("用户管理").first().waitFor({ timeout: 10000 });
    const shellText = await page.evaluate(() => document.body.innerText);
    assert(shellText.includes("权限对照") && !shellText.includes("账号管理") && !shellText.includes("账号绑定"), "平台超管登录后进入控制台，旧账号/绑定导航已退场");
    await page.goto(BASE + "/permissions", { waitUntil: "networkidle" });
    await page.getByText("账号与安全", { exact: true }).first().waitFor({ timeout: 10000 }).catch(() => {});
    await page.waitForTimeout(500);
    assert(await page.evaluate(() => document.body.innerText.includes("权限对照")), "权限对照页可访问");
    await page.getByTitle("退出登录").click();
    await page.waitForTimeout(800);
    assert(await page.evaluate(() => document.body.innerText.includes("登录名")), "退出回到登录页");
  } finally {
    await browser.close();
  }

  console.log(JSON.stringify({ ok: true, checks: ["bootstrap","accounts","invite","login","rate_limit","session_single","session_multi","idle_max","password","reset","disable","audit","zero_leak","ui"], port: PORT }));
} finally {
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
  try { fs.closeSync(logFd); } catch {}
  await sleep(300);
  fs.rmSync(TMP, { recursive: true, force: true });
}
