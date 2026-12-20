import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { clearDateTime, inspectDateTimePicker, setDateTime } from "./date-time-helper.mjs";
// M4.1–M4.3 的回归：签发（明文只出现一次）、列表（前缀 / 状态 / 近况）、到期即 401、吊销立即 401、
// 校验类拒绝、重放不重签、明文零留存，以及老库（缺到期列）与「网关看不到到期列就拦」。
// 全部走真实链路：界面或接口产出变更文档 → 管理面 → 网关二进制落库 → 用明文请求网关。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-keys.mjs
// 脚本输出里不打印任何明文，只打印它的长度和出现次数。
import { chromium } from "playwright";
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
// 运行态目录（口令文件与三个库）在本仓库的 .local/，用 AGW_LOCAL_DIR 改
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const KEYS_DB = path.join(LOCAL, "db", "gw-keys.db");
const REGISTRY = path.join(LOCAL, "db", "gw-reg.db");
const ADMIN_LOG = path.join(LOCAL, "run", "admin.log");
const GATEWAY_LOG = path.join(LOCAL, "run", "gateway.log");
const env = fs.readFileSync(ENV_FILE, "utf8");
// 口令只从环境文件里取，不写进脚本，也不打印
const pick = (name) =>
  (new RegExp("^export " + name + "=(.*)$", "m").exec(env) || [])[1]?.trim().replace(/^['"]|['"]$/g, "") ?? "";
const GATEWAY_ADMIN = pick("GATEWAY_ADMIN_TOKEN");
const BIN = pick("GATEWAY_BIN");

const BASE = "http://localhost:8788";
const GW = "http://127.0.0.1:18080";
const UP_PORT = 18190; // 本机假上游：对任何请求都回 200
const GW2_PORT = 18089; // 用老库（没有到期列）另起一个临时网关
const PLANE_PORT = 8796; // 指向临时网关（老库）的临时管理面
const PLANE2_PORT = 8797; // 指向常驻网关（看得到到期列）、身份库却是老库的临时管理面
const PLAIN_REG = "/tmp/m4-plain-reg.db";
const PLAIN_KEYS = "/tmp/m4-plain-keys.db";
const ADMIN2 = "check-keys-temp-admin-" + crypto.randomBytes(8).toString("hex");

const PROVIDER = "dsp-key-show";
const ENDPOINT = "ds-key-show-1";
const MODEL = "key-show-model";
const ORG = "org-key-main";
const ORG_NAME = "密钥回归用组织";
const ORG_OFF = "org-key-off";
const SUBJ = "subj-key-api";
const SUBJ_NAME = "支付服务";
const SUBJ_OFF = "subj-key-off"; // 停用的主体
const SUBJ_UNDER_OFF = "subj-key-under-off"; // 挂在停用组织下的主体
const ORG_IDS = [ORG, ORG_OFF];
const SUBJ_IDS = [SUBJ, SUBJ_OFF, SUBJ_UNDER_OFF, "subj-key-on"]; // 最后一个给重放用例

const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const start = (cmd, args, extra) => {
  const child = spawn(cmd, args, { cwd: ROOT, stdio: "ignore", env: { ...process.env, ...extra } });
  children.push(child);
  return child;
};
const waitApi = async (port) => {
  for (let i = 0; i < 40; i++) {
    if (await fetch("http://localhost:" + port + "/api/health").then((r) => r.ok).catch(() => false)) return true;
    await sleep(300);
  }
  return false;
};
const waitHealth = async (port) => {
  for (let i = 0; i < 40; i++) {
    if (await fetch("http://127.0.0.1:" + port + "/healthz").then((r) => r.ok).catch(() => false)) return true;
    await sleep(300);
  }
  return false;
};
const runSql = (db, statement) => execFileSync("sqlite3", [db, statement]).toString();
const quoted = (ids) => ids.map((id) => "'" + id + "'").join(",");
const count = (text, needle) => (needle ? text.split(needle).length - 1 : -1);
const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);
const sizeOf = (file) => (fs.existsSync(file) ? fs.statSync(file).size : 0);
// 日志是追加写的：只看这次脚本启动之后新增的那一段（按字节切，避免汉字把偏移算错）
const since = (file, start) => (fs.existsSync(file) ? fs.readFileSync(file).subarray(start).toString("utf8") : "");
const tableExists = (db, table) =>
  runSql(db, "SELECT name FROM sqlite_master WHERE type='table' AND name='" + table + "';").trim() === table;
const DICT_ENTRIES = {
  application: ["payment-ui", "ui-application"],
  tool: ["billing-bot", "ui-tool"],
};
const cleanFixtures = () => {
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "'; DELETE FROM providers WHERE id='" + PROVIDER + "';");
  // 签出来的密钥编号是从变更号推的，脚本不认得：按主体整批清
  runSql(
    KEYS_DB,
    "DELETE FROM virtual_keys WHERE subject_id IN (" + quoted(SUBJ_IDS.concat(["u-plain"])) + ");" +
      "DELETE FROM subjects WHERE id IN (" + quoted(SUBJ_IDS) + ");" +
      "DELETE FROM organizations WHERE id IN (" + quoted(ORG_IDS) + ");" +
      (tableExists(KEYS_DB, "teams")
        ? "DELETE FROM team_memberships WHERE team_id IN ('team-key-model');" +
          "DELETE FROM projects WHERE id IN ('ui-project','payment-gateway') AND team_id='team-key-model';" +
          "DELETE FROM teams WHERE id='team-key-model';" +
          "DELETE FROM organization_memberships WHERE user_id IN (" + quoted(SUBJ_IDS) + ");" +
          "DELETE FROM users WHERE id IN (" + quoted(SUBJ_IDS) + ");"
        : "") +
      (tableExists(KEYS_DB, "dictionary_entries")
        ? Object.entries(DICT_ENTRIES)
            .map(([kind, ids]) => "DELETE FROM dictionary_entries WHERE kind='" + kind + "' AND id IN (" + quoted(ids) + ");")
            .join("")
        : "")
  );
};

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
const logStart = { admin: sizeOf(ADMIN_LOG), gateway: sizeOf(GATEWAY_LOG) };
const secrets = []; // 这次脚本见过的所有明文，最后逐个核对没有留在别处
let expiresAt = ""; // 带到期签发用的到期时刻（收尾的断言表要拿它比对）
try {
  start("/usr/bin/python3", [path.join(ROOT, "scripts", "probe-upstream.py"), String(UP_PORT), "200", "/tmp/m4-upstream.log"]);
  await sleep(600);
  cleanFixtures();

  // 已迁移到 keys v5 的身份库里，签密钥带的默认项目必须存在于归属字典且启用
  if (tableExists(KEYS_DB, "dictionary_entries")) {
    const names = { project: "项目", application: "应用", tool: "工具" };
    runSql(
      KEYS_DB,
      Object.entries(DICT_ENTRIES)
        .map(([kind, ids]) =>
          ids
            .map(
              (id) =>
                "INSERT OR IGNORE INTO dictionary_entries (kind, id, tenant_id, name, enabled) VALUES ('" +
                kind + "','" + id + "','t1','" + names[kind] + " " + id + "',1);"
            )
            .join("")
        )
        .join("")
    );
  }
  // 身份库夹具：一个停用的组织（启用中的组织和签发用的主体下面经接口新建）；一个备用的启用主体、一个停用的主体、一个挂在停用组织下的主体
  runSql(
    KEYS_DB,
    "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('" + ORG_OFF + "', 't1', 'internal', 0);" +
      "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('subj-key-on', 't1', 'person', '" + ORG + "', 1);" +
      "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('" + SUBJ_OFF + "', 't1', 'person', '" + ORG + "', 0);" +
      "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('" + SUBJ_UNDER_OFF + "', 't1', 'person', '" + ORG_OFF + "', 1);" +
      "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('subj-key-on', 't1', 'internal', 'subj-key-on', '重放用户', 1, 'active');" +
      "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('" + SUBJ_OFF + "', 't1', 'internal', '" + SUBJ_OFF + "', '停用用户', 0, 'disabled');" +
      "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('" + SUBJ_UNDER_OFF + "', 't1', 'internal', '" + SUBJ_UNDER_OFF + "', '停用组织用户', 1, 'active');" +
      "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('subj-key-on', '" + ORG + "', 'org_member', 1);" +
      "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" + SUBJ_OFF + "', '" + ORG + "', 'org_member', 1);" +
      "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" + SUBJ_UNDER_OFF + "', '" + ORG_OFF + "', 'org_member', 1);"
  );

  // 用一把密钥发一次对话请求；返回网关给的状态码
  const chat = async (keyText) => {
    const res = await fetch(GW + "/v1/messages", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer " + keyText },
      body: JSON.stringify({ model: MODEL, max_tokens: 16, messages: [{ role: "user", content: "hi" }] }),
    });
    await res.text();
    return res.status;
  };

  const login = async (page, base) => {
    await page.goto(base + "/", { waitUntil: "networkidle" });
    await loginAdmin(page, { waitMs: 1200 });
  };
  const loginWith = async (page, base) => {
    await page.goto(base + "/", { waitUntil: "networkidle" });
    await loginAdmin(page, { waitMs: 1200 });
  };
  // 走管理面的预览 → 应用（与界面同一个入口）。planOnly 为真时只预览
  const apply = (page, ops, reason, planOnly = false) =>
    page.evaluate(
      async ({ ops, reason, planOnly, password }) => {
        const post = (url, body, headers = {}) =>
          fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) }).then(async (r) => ({
            status: r.status,
            body: await r.json().catch(() => ({})),
          }));
        const plan = await post("/api/change/plan", { ops, reason });
        // 校验没过时管理面回的是 200，原因在报告里；被管理面自己拦下时是 422
        if (planOnly || !plan.body.change_token) {
          return {
            plan: { status: plan.status, ok: plan.body.report?.ok, reload_required: plan.body.report?.reload_required, changes: plan.body.report?.changes ?? [], errors: plan.body.report?.errors ?? plan.body.detail, error: plan.body.error, token: !!plan.body.change_token },
          };
        }
        // M9.4：敏感操作（密钥签发 / 吊销 / 改到期）先核对当前密码换一次性再认证凭证
        let proof = "";
        if (plan.body.reauth?.required) {
          const reauthed = await post("/api/auth/reauth", { password, change_token: plan.body.change_token });
          if (reauthed.status !== 200 || !reauthed.body.reauth_token) {
            return {
              plan: { status: plan.status, reload_required: plan.body.report?.reload_required },
              applied: { error: reauthed.body.error ?? "reauth_failed", status: reauthed.status },
            };
          }
          proof = reauthed.body.reauth_token;
        }
        const applied = await post("/api/change/apply", { change_token: plan.body.change_token }, proof ? { "X-Reauth-Token": proof } : {});
        return {
          plan: { status: plan.status, reload_required: plan.body.report?.reload_required },
          applied: applied.body,
        };
      },
      { ops, reason, planOnly, password: TEST_PASSWORD }
    );
  const getJson = (page, url) => page.evaluate((u) => fetch(u).then((r) => r.json()), url);
  const keyOf = async (page, id) => (await getJson(page, "/api/keys")).keys?.find((k) => k.id === id);
  const keysUnder = async (page, subjectId) => ((await getJson(page, "/api/keys")).keys ?? []).filter((k) => k.subject_id === subjectId);
  // 等预览确认框变成可确认，点「确认并应用」，等它报「已落库」，再点「完成」
  const confirmDialog = async (page) => {
    const button = page.getByRole("button", { name: "确认并应用" });
    await button.waitFor({ state: "visible", timeout: 20000 });
    const reauth = page.locator("#reauth-password");
    if (await reauth.count()) await reauth.fill(TEST_PASSWORD);
    await page.waitForFunction(
      () => {
        const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
        return found && !found.disabled;
      },
      null,
      { timeout: 20000 }
    );
    await button.click();
    await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
    const done = page.getByRole("button", { name: "完成" });
    if (await done.count()) await done.first().click();
    await page.waitForTimeout(600);
  };
  // 签发用：点「确认并应用」后确认框自己关掉、明文卡弹出来
  const confirmIssue = async (page) => {
    const button = page.getByRole("button", { name: "确认并应用" });
    await button.waitFor({ state: "visible", timeout: 20000 });
    const reauth = page.locator("#reauth-password");
    if (await reauth.count()) await reauth.fill(TEST_PASSWORD);
    await page.waitForFunction(
      () => {
        const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
        return found && !found.disabled;
      },
      null,
      { timeout: 20000 }
    );
    await button.click();
    const card = page.locator('[role="dialog"]').filter({ hasText: "密钥已签发" });
    await card.waitFor({ timeout: 30000 });
    await page.waitForTimeout(300);
    return card;
  };
  const shot = (page, name) => page.screenshot({ path: "/tmp/m4-" + name + ".png" });
  const overflow = (page) =>
    page.evaluate(() => {
      const main = document.querySelector("main");
      return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
    });
  // 业务行怎么找：第一格里写着编号或前缀，并且这一行带操作按钮
  const findRow = (page, id) =>
    page.evaluate((id) => {
      const row = [...document.querySelectorAll("tr")].find(
        (tr) =>
          (tr.cells[0]?.innerText ?? "").split("\n").map((s) => s.trim()).includes(id) &&
          tr.querySelectorAll("button").length > 0
      );
      if (!row) return false;
      row.scrollIntoView({ block: "center" });
      return true;
    }, id);
  const rowAction = async (page, id, label) => {
    if (!(await findRow(page, id))) throw new Error("页面上找不到这一行：" + id);
    await page.evaluate(
      ({ id, label }) => {
        const row = [...document.querySelectorAll("tr")].find(
          (tr) =>
            (tr.cells[0]?.innerText ?? "").split("\n").map((s) => s.trim()).includes(id) &&
            tr.querySelectorAll("button").length > 0
        );
        [...(row?.querySelectorAll("button") ?? [])].find((b) => b.textContent?.trim() === label)?.click();
      },
      { id, label }
    );
  };
  const rowText = (page, id) =>
    page.evaluate(
      (id) =>
        [...document.querySelectorAll("tr")].find((tr) => (tr.cells[0]?.innerText ?? "").includes(id))?.innerText ?? null,
      id
    );

  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page, BASE);

  // 对话请求要能到达上游：登记一个指向假上游的接入点
  const endpointOp = {
    op: "endpoint.upsert",
    id: ENDPOINT,
    provider_id: PROVIDER,
    model_name: MODEL,
    native_format: "anthropic_messages",
    upstream_model: "deepseek-flash",
    base_url: "http://127.0.0.1:" + UP_PORT,
    model_kind: "chat",
    priority: 1,
    enabled: true,
  };
  await apply(page, [{ op: "provider.upsert", id: PROVIDER, name: "密钥回归用接入方", credential_ref: "DEEPSEEK_API_KEY", enabled: true }], "密钥回归：接入方");
  await apply(page, [endpointOp], "密钥回归：接入点");
  // A 阶段演示判据第 1 条的前两步：经接口新建一个外部组织，再在它下面新建一个主体
  const orgMade = await apply(
    page,
    [{ op: "org.upsert", id: ORG, tenant_id: "t1", kind: "external", enabled: true, name: ORG_NAME }],
    "密钥回归：新建外部组织"
  );
  const userMade = await apply(
    page,
    [{ op: "user.upsert", id: SUBJ, tenant_id: "t1", kind: "internal", display_name: SUBJ_NAME, enabled: true, status: "active" }],
    "密钥回归：新建用户"
  );
  const memberMade = await apply(
    page,
    [{ op: "org.member.upsert", user_id: SUBJ, organization_id: ORG, user_role: "org_member", enabled: true }],
    "密钥回归：组织成员"
  );
  // 组织页的启用中统计仍读 subjects 兼容展示行（T4 清理），主体行只作展示，不再用于签发
  runSql(
    KEYS_DB,
    "INSERT OR REPLACE INTO subjects (id, tenant_id, kind, org_id, enabled, name) VALUES ('" + SUBJ + "', 't1', 'person', '" + ORG + "', 1, '" + SUBJ_NAME + "');"
  );
  out.demo = { orgExit: orgMade.applied?.exit_code, subjExit: userMade.applied?.exit_code, memberExit: memberMade.applied?.exit_code };
  if (tableExists(KEYS_DB, "teams")) {
    runSql(
      KEYS_DB,
      "INSERT OR REPLACE INTO teams (id, tenant_id, organization_id, name, enabled) VALUES ('team-key-model', 't1', '" + ORG + "', '密钥回归团队', 1);" +
        "INSERT OR REPLACE INTO team_memberships (team_id, user_id, role, enabled) VALUES ('team-key-model', '" + SUBJ + "', 'admin', 1);" +
        "INSERT OR REPLACE INTO projects (id, tenant_id, team_id, name, enabled) VALUES ('ui-project', 't1', 'team-key-model', '界面项目', 1);" +
        "INSERT OR REPLACE INTO projects (id, tenant_id, team_id, name, enabled) VALUES ('payment-gateway', 't1', 'team-key-model', '支付网关', 1);"
    );
  }
  await sleep(800);

  // ── 1. 接口签发：明文只出现一次，签完立刻能用 ──
  const before = await keysUnder(page, SUBJ);
  const issued = await apply(
    page,
    [{
      op: "key.create", user_id: SUBJ, team_id: "team-key-model", project_id: "payment-gateway",
      application_id: "payment-ui", tool_id: "billing-bot", note: "接口签的",
    }],
    "密钥回归：接口签发"
  );
  const secret1 = typeof issued.applied?.secret === "string" ? issued.applied.secret : "";
  if (secret1) secrets.push(secret1);
  const after1 = issued.applied?.report?.changes?.[0]?.after ?? {};
  out.issue = {
    exit: issued.applied?.exit_code,
    reloadRequired: issued.plan?.reload_required,
    reloadCalled: issued.applied?.reload?.called,
    secretLooksRight: /^agw-t1-[0-9a-f]{64}$/.test(secret1),
    secretLen: secret1.length,
    // 整份应用响应里明文只能出现一次；报告（changes）里一次都不能有
    secretCountInResponse: count(JSON.stringify(issued.applied ?? {}), secret1),
    secretCountInReport: count(JSON.stringify(issued.applied?.report ?? {}), secret1),
    afterKeys: Object.keys(after1).sort(),
    hasHash: "key_hash" in after1,
    prefixIsHeadOfSecret: Boolean(after1.key_prefix) && secret1.startsWith(after1.key_prefix),
    prefixLen: after1.key_prefix?.length ?? 0,
    tenant: after1.tenant_id,
    subject: after1.subject_id,
    enabled: after1.enabled,
    note: after1.note,
    project: after1.default_project_id,
    application: after1.default_application_id,
    tool: after1.default_tool_id,
    createdLooksRight: /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(after1.created_at ?? ""),
    notes: issued.applied?.report?.notes ?? null,
  };
  const key1 = after1.id;
  out.issue.keyWorks = await chat(secret1);
  out.issue.added = (await keysUnder(page, SUBJ)).length - before.length;
  await sleep(900); // 用量事件是异步落库的
  // 后台看得到这次调用：用量事件接口按密钥筛得到，用量事件页（默认新到旧）上也列得出来
  const events = key1 ? await getJson(page, "/api/usage/events?key=" + encodeURIComponent(key1)) : {};
  out.issue.usageEvents = (events.events ?? events.rows ?? []).filter((event) => event.virtual_key_id === key1).length;
  await page.goto(BASE + "/usage", { waitUntil: "networkidle" });
  await page.waitForTimeout(900);
  out.issue.usagePageListsIt = (await page.evaluate(() => document.querySelector("main")?.innerText ?? "")).includes(key1 ?? "@@none");
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  const list1 = key1 ? await keyOf(page, key1) : undefined;
  out.list = list1 && {
    status: list1.status,
    key_prefix: list1.key_prefix,
    created_at: list1.created_at,
    expires_at: Object.hasOwn(list1, "expires_at"),
    note: list1.note,
    default_project_id: list1.default_project_id,
    default_application_id: list1.default_application_id,
    default_tool_id: list1.default_tool_id,
    subject_name: list1.subject_name,
    org_name: list1.org_name,
    last_used_at: list1.last_used_at,
    month_calls: list1.month_calls,
  };
  const change1 = (await getJson(page, "/api/changes?limit=10")).changes?.find((row) => (row.reason ?? "").includes("密钥回归：接口签发"));
  out.audit = change1 && {
    category: change1.category,
    scope: change1.scope,
    hasHash: JSON.stringify(change1).includes("key_hash"),
    secretCount: count(JSON.stringify(change1), secret1),
    diffKeys: Object.keys(change1.changes?.[0]?.diff ?? {}).sort(),
  };

  // ── 2. 重放：同一份变更再提交，不重签、不给明文 ──
  const replayDoc = {
    change_id: "c_keyreg-replay-" + crypto.randomBytes(6).toString("hex"),
    actor: "admin",
    reason: "密钥回归：重放",
    source_ip: "127.0.0.1",
    ops: [{ op: "key.create", user_id: "subj-key-on", organization_id: ORG }],
  };
  const runBin = (doc) =>
    JSON.parse(
      execFileSync(BIN, ["admin", "apply", "--registry", REGISTRY, "--keys", KEYS_DB], {
        input: JSON.stringify(doc),
        encoding: "utf8",
      })
    );
  const replayBefore = await keysUnder(page, "subj-key-on");
  const first = runBin(replayDoc);
  const secretR = first.changes?.[0]?.secret ?? "";
  if (secretR) secrets.push(secretR);
  const second = runBin(replayDoc);
  out.replay = {
    firstOk: first.ok === true && first.mode === "apply" && typeof secretR === "string" && secretR.length > 0,
    secondOk: second.ok === true && second.replayed === true && second.exit_code === 0 && second.mode === "replay",
    secondHasSecret: "secret" in (second.changes?.[0] ?? {}) || JSON.stringify(second).includes(secretR),
    secondNotes: second.notes ?? null,
    added: (await keysUnder(page, "subj-key-on")).length - replayBefore.length,
  };
  const planOut = JSON.parse(
    execFileSync(BIN, ["admin", "apply", "--registry", REGISTRY, "--keys", KEYS_DB, "--plan"], {
      input: JSON.stringify({ ...replayDoc, change_id: "c_keyreg-plan-" + crypto.randomBytes(6).toString("hex") }),
      encoding: "utf8",
    })
  );
  out.preview = { ok: planOut.ok, mode: planOut.mode, hasSecretField: JSON.stringify(planOut).includes('"secret"') };

  // ── 3. 到期：带到期时间签发能用；把库里的到期时间改成过去就 401，列表同步显示已过期 ──
  expiresAt = new Date(Date.now() + 3600 * 1000).toISOString().slice(0, 19) + "Z";
  const issued2 = await apply(page, [{ op: "key.create", user_id: SUBJ, organization_id: ORG, expires_at: expiresAt }], "密钥回归：带到期签发");
  const secret2 = typeof issued2.applied?.secret === "string" ? issued2.applied.secret : "";
  if (secret2) secrets.push(secret2);
  const key2 = issued2.applied?.report?.changes?.[0]?.after?.id;
  // 密钥列表的启用中状态与组织页的「启用中」是现在能认证的把数：过期前算这两把，过期后少一把
  const enabledCounts = async () => ({
    keys: ((await getJson(page, "/api/keys")).keys ?? []).filter((k) => k.subject_id === SUBJ && k.status === "active").length,
    orgs: (await getJson(page, "/api/organizations")).organizations?.find((o) => o.id === ORG)?.enabled_key_count,
  });
  out.expiry = { exit: issued2.applied?.exit_code, worksBefore: await chat(secret2), stored: (await keyOf(page, key2))?.expires_at };
  out.expiry.enabledBefore = await enabledCounts();
  runSql(KEYS_DB, "UPDATE virtual_keys SET expires_at='2000-01-01T00:00:00Z' WHERE id='" + key2 + "';");
  out.expiry.statusAfter = (await keyOf(page, key2))?.status;
  out.expiry.enabledAfter = await enabledCounts();
  out.expiry.after = await chat(secret2);

  // ── 4. 预览阶段的拒绝 ──
  const reject = async (ops, label, needle, wantStatus = 200) => {
    const result = await apply(page, ops, "密钥回归：" + label, true);
    out[label] = { status: result.plan.status, ok: result.plan.ok, error: result.plan.error, errors: result.plan.errors };
    // 二进制在开库之前就拒掉的（例如审计分类对不上）没有报告，只有 stderr 的一句话：ok 是 undefined
    return result.plan.status === wantStatus && result.plan.ok !== true && JSON.stringify(result.plan.errors).includes(needle);
  };
  out.rejections = {
    userDisabled: await reject([{ op: "key.create", user_id: SUBJ_OFF, organization_id: ORG }], "userDisabled", "用户已停用"),
    orgDisabled: await reject([{ op: "key.create", user_id: SUBJ_UNDER_OFF, organization_id: ORG_OFF }], "orgDisabled", "组织已停用"),
    userMissing: await reject([{ op: "key.create", user_id: "user-nope", organization_id: ORG }], "userMissing", "用户不存在"),
    legacySubjectOnly: await reject([{ op: "key.create", subject_id: SUBJ }], "legacySubjectOnly", "密钥必须至少给"),
    expiryPast: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, expires_at: "2000-01-01T00:00:00Z" }], "expiryPast", "到期时间已经过去"),
    expiryNoZone: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, expires_at: "2999-12-31 23:59:59" }], "expiryNoZone", "到期时间不合法"),
    noteTooLong: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, note: "长".repeat(257) }], "noteTooLong", "备注最长"),
    projectBad: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, project_id: "有 空格" }], "projectBad", "project_id 非法"),
    applicationBad: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, application_id: "有 空格" }], "applicationBad", "application_id 非法"),
    toolBad: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, tool_id: "有 空格" }], "toolBad", "tool_id 非法"),
    applicationMissing: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, application_id: "app-none" }], "applicationMissing", "应用不在归属字典"),
    toolMissing: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG, tool_id: "tool-none" }], "toolMissing", "工具不在归属字典"),
    revokeMissing: await reject([{ op: "key.revoke", id: "vk-nope" }], "revokeMissing", "密钥不存在"),
    mixedDoc: await reject([{ op: "key.create", user_id: SUBJ, organization_id: ORG }, { op: "org.disable", id: ORG }], "mixedDoc", "不能和组织、主体类变更写在同一份文档", 422),
  };
  out.orgStillOn = ((await getJson(page, "/api/organizations")).organizations ?? []).find((o) => o.id === ORG)?.enabled;

  // ── 5. 界面：签发、明文卡、吊销 ──
  await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
  // 等列表里出现这次签的密钥那一行，不靠固定等待
  await page.locator("tr", { hasText: SUBJ }).first().waitFor({ timeout: 20000 });
  await page.waitForTimeout(300);
  out.page = {
    title: await page.getByRole("heading", { name: "虚拟 Key" }).count(),
    issueButton: await page.getByRole("button", { name: "签发 Key" }).isEnabled(),
    row: await rowText(page, key1),
  };
  // 吊销：行内先确认；确认框给出这把密钥与近 30 天调用数；吊销后同一份明文 401
  await rowAction(page, key1, "吊销");
  await page.getByRole("button", { name: "确认吊销" }).waitFor({ timeout: 10000 });
  out.revokeInlineText = /不可逆|确认吊销/.test((await rowText(page, key1)) ?? "");
  await shot(page, "key-revoke-inline-1440");
  await page.getByRole("button", { name: "确认吊销" }).click();
  const revokeDialog = page.locator('[role="dialog"]').filter({ hasText: "吊销密钥 " });
  // 标题一出来就匹配到「吊销密钥」，影响面是预览回来才渲染的：等到「（主体 …）」出现再读整段（整轮回归跑下来机器忙，预览会慢半拍）
  await revokeDialog.getByText(/（主体 /).first().waitFor({ timeout: 20000 });
  out.revokeImpactText = await revokeDialog.innerText();
  await shot(page, "key-revoke-confirm-1440");
  await confirmDialog(page);
  out.revoke = { after: await chat(secret1), status: (await keyOf(page, key1))?.status };
  await page.reload({ waitUntil: "networkidle" });
  await page.waitForTimeout(600);
  out.revoke.rowHasButton = await page.evaluate(
    (id) =>
      [...document.querySelectorAll("tr")].find((tr) => (tr.cells[0]?.innerText ?? "").includes(id))?.querySelectorAll("button").length ?? -1,
    key1
  );
  // 再吊销一次：允许，不产生变化
  const again = await apply(page, [{ op: "key.revoke", id: key1 }], "密钥回归：重复吊销");
  out.revoke.againExit = again.applied?.exit_code;

  // 界面上签一把：新身份模型按归属类型选用户/团队/项目，旧库回退主体下拉；不填到期；明文卡出现一次，关掉就没了
  await page.getByRole("button", { name: "签发 Key" }).click();
  await page.getByText("签发密钥").first().waitFor({ timeout: 10000 });
  await page.locator("#key-grant-type, #key-subject").first().waitFor({ timeout: 10000 });
  const isNewForm = (await page.locator("#key-grant-type").count()) > 0;
  let options = [];
  let orgShown = false;
  if (isNewForm) {
    await page.locator("#key-grant-type").selectOption("team_member");
    await page.locator("#key-user").selectOption(SUBJ);
    await page.locator("#key-team").selectOption("team-key-model");
    await page.locator("#key-project").selectOption("ui-project");
    options = await page.locator("#key-user option").allInnerTexts();
    if (await page.locator("#key-organization").count()) {
      const orgText = await page.locator("#key-organization option:checked").innerText().catch(() => "");
      orgShown = orgText.includes(ORG_NAME) || (await page.locator("#key-organization").inputValue()) === ORG;
    } else {
      orgShown = true; // 团队成员密钥的组织由团队带出，表单不单独选
    }
  } else {
    await page.locator("#key-subject").waitFor({ timeout: 10000 });
    await page.locator("#key-subject").click();
    await page.getByRole("option").first().waitFor({ timeout: 10000 });
    options = await page.getByRole("option").allInnerTexts();
    await page.getByRole("option", { name: new RegExp(SUBJ_NAME) }).click();
    await page.locator("#key-project").fill("ui-project");
    orgShown = (await page.locator("#key-org").inputValue()).includes(ORG_NAME);
  }
  await page.locator("#key-application").fill("ui-application");
  await page.locator("#key-tool").fill("ui-tool");
  await page.locator("#key-note").fill("界面上签的");
  const expiryPicker = page.locator("#key-expires");
  const expiryPickerInfo = await inspectDateTimePicker(page, expiryPicker);
  const expiryPicked = await setDateTime(page, expiryPicker, "2030-01-01T00:00:00+08:00");
  const expiryCleared = await clearDateTime(page, expiryPicker);
  out.form = {
    options,
    listsDisabledSubject: options.some((text) => text.includes(SUBJ_OFF)) || options.some((text) => text.includes(SUBJ_UNDER_OFF)),
    orgShown,
    expiryEnabled: await expiryPicker.isEnabled(),
    expirySlot: await expiryPicker.getAttribute("data-slot"),
    expiryNativeInput: (await page.locator("input#key-expires").count()) === 0,
    expiryCalendarOk:
      expiryPickerInfo.dayButtons === 42 &&
      expiryPickerInfo.hourSelect === 1 &&
      expiryPickerInfo.minuteSelect === 1 &&
      expiryPickerInfo.hasNow &&
      expiryPickerInfo.hasClear,
    expiryRoundTrip: Date.parse(expiryPicked) === Date.parse("2030-01-01T00:00:00+08:00") && expiryCleared === "",
  };
  await shot(page, "key-form-1440");
  const uiBefore = await keysUnder(page, SUBJ);
  await page.getByRole("button", { name: "预览变更" }).click();
  const card = await confirmIssue(page);
  // 卡上的文字要留档核对，但明文那一行要抹掉；截图把明文那一块遮起来
  const cardText = await card.innerText();
  const secretUi = (await card.locator(".break-all").innerText()).trim();
  if (secretUi) secrets.push(secretUi);
  out.cardText = secretUi ? cardText.split(secretUi).join("<明文已略>") : cardText;
  await page.screenshot({ path: "/tmp/m4-key-card-1440.png", mask: [page.locator('[role="dialog"] .break-all')] });
  await card.getByRole("button", { name: "复制并关闭" }).click();
  await page.locator('[role="dialog"]').filter({ hasText: "密钥已签发" }).waitFor({ state: "detached", timeout: 10000 });
  await page.waitForTimeout(500);
  out.uiIssue = {
    secretLooksRight: /^agw-t1-[0-9a-f]{64}$/.test(secretUi),
    added: (await keysUnder(page, SUBJ)).length - uiBefore.length,
    bodyHasSecretAfterClose: (await page.evaluate(() => document.body.innerText)).includes(secretUi),
    storageHasSecret: await page.evaluate(
      (s) => JSON.stringify({ ...localStorage, ...sessionStorage }).includes(s),
      secretUi
    ),
    works: await chat(secretUi),
  };
  const uiKey = ((await keysUnder(page, SUBJ)) ?? []).find((k) => k.note === "界面上签的");
  out.uiIssue.row = uiKey && {
    status: uiKey.status,
    prefix: uiKey.key_prefix,
    project: uiKey.default_project_id,
    application: uiKey.default_application_id,
    tool: uiKey.default_tool_id,
  };

  // ── 5b. 轮换：一份文档组合 key.create + key.set_expiry；预览两条改动；新明文只出现一次；旧 key 宽限截止落库且仍可用 ──
  if (uiKey) {
    const graceIso = "2999-12-31T15:59:59Z";
    const rotateOps = [
      {
        op: "key.create", user_id: SUBJ, team_id: "team-key-model", project_id: "ui-project",
        application_id: "ui-application", tool_id: "ui-tool", note: "轮换自 " + uiKey.id,
      },
      { op: "key.set_expiry", id: uiKey.id, expires_at: graceIso },
    ];
    const beforeRotate = await keysUnder(page, SUBJ);
    const rotatePreview = await apply(page, rotateOps, "密钥回归：轮换预览", true);
    const rotated = await apply(page, rotateOps, "密钥回归：轮换");
    const newSecret = rotated.applied?.secret ?? null;
    if (newSecret) secrets.push(newSecret);
    const afterRotate = await keysUnder(page, SUBJ);
    const oldAfter = afterRotate.find((k) => k.id === uiKey.id);
    const rotatedNew = afterRotate.find((k) => k.note === "轮换自 " + uiKey.id);
    out.rotate = {
      inheritedProject: rotatedNew?.default_project_id,
      inheritedApplication: rotatedNew?.default_application_id,
      inheritedTool: rotatedNew?.default_tool_id,
      previewOk: rotatePreview.plan?.ok === true,
      previewOps: (rotatePreview.plan?.changes ?? []).map((c) => c.op),
      previewReload: rotatePreview.plan?.reload_required,
      exit: rotated.applied?.exit_code,
      reloadRequired: rotated.plan?.reload_required,
      added: afterRotate.length - beforeRotate.length,
      oldExpires: oldAfter?.expires_at ?? null,
      secretLooksRight: typeof newSecret === "string" && /^agw-t1-[0-9a-f]{64}$/.test(newSecret),
      newWorks: newSecret ? await chat(newSecret) : null,
      oldStillWorksInGrace: await chat(secretUi),
      leakedOldSecret: rotated.applied ? JSON.stringify(rotated.applied).includes(secretUi) : null,
    };
    // 界面：轮换弹窗可打开、取消不落库
    await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
    await page.locator("tr", { hasText: SUBJ }).first().waitFor({ timeout: 20000 });
    await page.waitForTimeout(300);
    await rowAction(page, uiKey.id, "轮换");
    await page.getByText("轮换密钥").first().waitFor({ timeout: 10000 });
    const rotateExpires = page.locator("#rotate-expires");
    const rotatePickerInfo = await inspectDateTimePicker(page, rotateExpires);
    out.rotateSheet = {
      hasGraceLabel: await page.getByText("旧密钥宽限期").count(),
      hasPreviewButton: await page.getByRole("button", { name: "预览变更" }).isEnabled(),
      expirySlot: await rotateExpires.getAttribute("data-slot"),
      expiryCalendarOk:
        rotatePickerInfo.dayButtons === 42 &&
        rotatePickerInfo.hourSelect === 1 &&
        rotatePickerInfo.minuteSelect === 1 &&
        rotatePickerInfo.hasClear,
      text: (await page.locator('[role="dialog"]').last().innerText().catch(() => "")).replace(/\n+/g, " ").slice(0, 240),
    };
    await page.getByRole("button", { name: "取消" }).last().click();
    await page.waitForTimeout(400);
    out.rotateSheet.cancelLeavesCount = (await keysUnder(page, SUBJ)).length === afterRotate.length;
  }

  await shot(page, "keys-1440");
  // 主区再窄（右侧 Agent 面板打开）表格也不许横向溢出：五列都要看得全
  out.tableOverflow = await page.evaluate(() => {
    const wrap = document.querySelector("table")?.parentElement;
    return wrap ? { scrollW: wrap.scrollWidth, clientW: wrap.clientWidth } : null;
  });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(700);
  await shot(page, "keys-1280");
  out.overflow1280 = await overflow(page);

  // 收尾：测试接入点与接入方是夹具，直接从登记库里删掉，再让网关重新加载
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "'; DELETE FROM providers WHERE id='" + PROVIDER + "';");
  await page.evaluate(() => fetch("/api/gateway/reload", { method: "POST" }));

  // ── 6. 明文零留存：列表、变更记录、管理面日志、网关日志里都检索不到 ──
  await sleep(800);
  const listJson = JSON.stringify(await getJson(page, "/api/keys"));
  const changesJson = JSON.stringify(await getJson(page, "/api/changes?limit=200"));
  const adminLog = since(ADMIN_LOG, logStart.admin);
  const gatewayLog = since(GATEWAY_LOG, logStart.gateway);
  out.zeroTrace = {
    secrets: secrets.length,
    allWellFormed: secrets.every((s) => /^agw-t1-[0-9a-f]{64}$/.test(s)),
    list: secrets.some((s) => listJson.includes(s)),
    changes: secrets.some((s) => changesJson.includes(s)),
    adminLog: secrets.some((s) => adminLog.includes(s)),
    gatewayLog: secrets.some((s) => gatewayLog.includes(s)),
    adminLogBytes: adminLog.length,
    gatewayLogBytes: gatewayLog.length,
  };

  // ── 7. 老库：没有到期列、没有展示名列 ──
  execFileSync("rm", ["-f", PLAIN_REG, PLAIN_KEYS]);
  runSql(
    PLAIN_REG,
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);" +
      "INSERT INTO providers VALUES ('px', '老库接入方', 'DEEPSEEK_API_KEY', 1);" +
      "INSERT INTO endpoints VALUES ('ex', 'px', 'm', 'anthropic_messages', 'm', 'https://api.example.com', 'chat', 1, 1, NULL, NULL, NULL);"
  );
  // 只有核心列加三个默认归属列（/api/keys 一直要读它们）：没有到期列，也没有主体、组织的展示名列
  runSql(
    PLAIN_KEYS,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT);" +
      "INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);" +
      "INSERT INTO subjects VALUES ('u1', 't1', 'person', 'o1', 1);" +
      "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled) VALUES ('legacy-1', 't1', 'u1', '" + crypto.createHash("sha256").update("legacy-plain").digest("hex") + "', 1);"
  );
  // 另起一个网关指着这个老库：它启动时看不到到期列
  start(BIN, [], {
    GATEWAY_LISTEN_ADDR: "127.0.0.1:" + GW2_PORT,
    GATEWAY_TOKEN: "keyreg-client-placeholder",
    GATEWAY_ADMIN_TOKEN: ADMIN2,
    GATEWAY_KEYS_STORE: "sqlite",
    GATEWAY_KEYS_SQLITE_PATH: PLAIN_KEYS,
    GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
    DEEPSEEK_API_KEY: "keyreg-upstream-placeholder",
  });
  out.tempGatewayUp = await waitHealth(GW2_PORT);
  await sleep(600);
  start(
    path.join(ROOT, ".venv", "bin", "uvicorn"),
    ["server.main:app", "--port", String(PLANE_PORT)],
    {
      GATEWAY_BASE_URL: "http://127.0.0.1:" + GW2_PORT,
      GATEWAY_ADMIN_TOKEN: ADMIN2,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: PLAIN_REG,
      GATEWAY_KEYS_SQLITE_PATH: PLAIN_KEYS,
    }
  );
  out.tempPlaneUp = await waitApi(PLANE_PORT);
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await loginWith(page2, "http://localhost:" + PLANE_PORT);
  out.legacy = {};
  const schema2 = await page2.evaluate(() => fetch("/api/gateway/schema").then((r) => r.json()));
  out.legacy.gatewaySees = schema2.keys?.gateway_sees ?? null;
  const legacyRows = (await getJson(page2, "/api/keys")).keys ?? [];
  out.legacy.listed = legacyRows.map((row) => ({
    id: row.id,
    status: row.status,
    hasPrefix: "key_prefix" in row,
    hasCreated: "created_at" in row,
    hasSubjectName: "subject_name" in row,
    subject: row.subject_id,
  }));
  out.legacy.usage = (await getJson(page2, "/api/keys")).usage;
  const plainCreate = { op: "key.create", user_id: "u1", organization_id: "o1" };
  const withExpiry = await apply(page2, [{ ...plainCreate, expires_at: "2999-12-31T00:00:00Z" }], "老库回归：带到期", true);
  out.legacy.withExpiry = { status: withExpiry.plan.status, ok: withExpiry.plan.ok, error: withExpiry.plan.error, errors: withExpiry.plan.errors };
  // 网关启动时没看到到期列：管理面在预览接口上就拦下，不调二进制
  out.legacy.blockedByPlane =
    withExpiry.plan.status === 422 && withExpiry.plan.error === "expiry_column_not_seen_by_gateway";
  const withProject = await apply(page2, [{ ...plainCreate, project_id: "p1" }], "老库回归：带项目", true);
  out.legacy.withProject = { status: withProject.plan.status, ok: withProject.plan.ok, errors: withProject.plan.errors };
  const plain = await apply(page2, [plainCreate], "老库回归：不带到期");
  out.legacy.plain = {
    exit: plain.applied?.exit_code ?? (plain.plan?.ok === false ? 2 : null),
    errors: plain.applied?.report?.errors ?? plain.plan?.errors ?? [],
    hasSecret: typeof plain.applied?.secret === "string",
  };


  // ── 8. 网关看得到到期列、二进制对着的老库却没有：预览通过管理面这一关，被二进制按缺列拒绝 ──
  start(
    path.join(ROOT, ".venv", "bin", "uvicorn"),
    ["server.main:app", "--port", String(PLANE2_PORT)],
    {
      GATEWAY_BASE_URL: GW,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: PLAIN_REG,
      GATEWAY_KEYS_SQLITE_PATH: PLAIN_KEYS,
    }
  );
  out.tempPlane2Up = await waitApi(PLANE2_PORT);
  const page3 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await loginWith(page3, "http://localhost:" + PLANE2_PORT);
  const binaryRejects = await apply(page3, [{ ...plainCreate, expires_at: "2999-12-31T00:00:00Z" }], "老库回归：网关看得到列、库没有列", true);
  out.binaryRejects = { status: binaryRejects.plan.status, ok: binaryRejects.plan.ok, errors: binaryRejects.plan.errors };
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  try {
    cleanFixtures();
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
  execFileSync("rm", ["-f", PLAIN_REG, PLAIN_KEYS]);
}

const checks = {
  // A 阶段演示判据第 1 条：新建外部组织 → 新建主体 → 签发 → 调通 → 后台看到这次调用（吊销在后面）
  demoPathUpToUsage: out.demo?.orgExit === 0 && out.demo?.subjExit === 0 && out.demo?.memberExit === 0 && out.issue?.usageEvents >= 1 && out.issue?.usagePageListsIt === true,
  // 签发
  issueSucceedsWithoutReload: out.issue?.exit === 0 && out.issue?.reloadRequired === false && out.issue?.reloadCalled === false,
  plaintextLooksRightAndWorks: out.issue?.secretLooksRight === true && out.issue?.keyWorks === 200 && out.issue?.added === 1,
  plaintextAppearsOnceOutsideReport: out.issue?.secretCountInResponse === 1 && out.issue?.secretCountInReport === 0,
  afterRowHasNoHash: out.issue?.hasHash === false,
  prefixIsHeadOfSecret: out.issue?.prefixIsHeadOfSecret === true && out.issue?.prefixLen === out.issue?.secretLen - 64 + 8,
  rowLandedAsRequested:
    out.issue?.tenant === "t1" &&
    out.issue?.subject === SUBJ &&
    out.issue?.enabled === true &&
    out.issue?.note === "接口签的" &&
    out.issue?.project === "payment-gateway" &&
    out.issue?.application === "payment-ui" &&
    out.issue?.tool === "billing-bot" &&
    out.issue?.createdLooksRight === true &&
    out.issue?.notes === null,
  auditIsKeyCategory: out.audit?.category === "key" && same(out.audit?.scope, [ORG]) && out.audit?.hasHash === false && out.audit?.secretCount === 0,
  // 列表
  listShowsPrefixStatusAndUsage:
    out.list?.status === "active" &&
    typeof out.list?.key_prefix === "string" &&
    typeof out.list?.created_at === "string" &&
    out.list?.note === "接口签的" &&
    out.list?.default_project_id === "payment-gateway" &&
    out.list?.default_application_id === "payment-ui" &&
    out.list?.default_tool_id === "billing-bot" &&
    out.list?.subject_name === SUBJ_NAME &&
    out.list?.org_name === ORG_NAME &&
    typeof out.list?.last_used_at === "string" &&
    out.list?.month_calls >= 1,
  // 重放与预览
  replayNeitherReissuesNorReturnsPlaintext: out.replay?.firstOk === true && out.replay?.secondOk === true && out.replay?.secondHasSecret === false && out.replay?.added === 1 && (out.replay?.secondNotes ?? []).length > 0,
  previewCarriesNoPlaintext: out.preview?.ok === true && out.preview?.mode === "plan" && out.preview?.hasSecretField === false,
  // 到期
  expiryFailsClosedAndListAgrees: out.expiry?.exit === 0 && out.expiry?.worksBefore === 200 && out.expiry?.stored === expiresAt && out.expiry?.statusAfter === "expired" && out.expiry?.after === 401,
  // 拒绝
  rejectionsAllCaught: Object.values(out.rejections ?? {}).every((ok) => ok === true) && out.orgStillOn === true,
  // 界面
  pageShown: out.page?.title === 1 && out.page?.issueButton === true && ((out.page?.row ?? "").includes(SUBJ_NAME) || (out.page?.row ?? "").includes(SUBJ)) && (out.page?.row ?? "").includes("启用中"),
  revokeInlineThenConfirmed: out.revokeInlineText === true && /吊销密钥/.test(out.revokeImpactText ?? "") && (out.revokeImpactText ?? "").includes(SUBJ) && (/近 30 天调用 \d+ 次/.test(out.revokeImpactText ?? "") || /算不出来/.test(out.revokeImpactText ?? "")),
  revokeFailsClosedImmediately: out.revoke?.after === 401 && out.revoke?.status === "revoked" && out.revoke?.rowHasButton === 0 && out.revoke?.againExit === 0,
  issueFormListsOnlyEligibleSubjects: out.form?.listsDisabledSubject === false && out.form?.orgShown === true && out.form?.expiryEnabled === true && out.form?.expirySlot === "date-time-picker" && out.form?.expiryNativeInput === true && out.form?.expiryCalendarOk === true && out.form?.expiryRoundTrip === true,
  cardShownOnceThenGone: /密钥已签发/.test(out.cardText ?? "") && /只显示这一次/.test(out.cardText ?? "") && out.uiIssue?.secretLooksRight === true && out.uiIssue?.added === 1 && out.uiIssue?.bodyHasSecretAfterClose === false && out.uiIssue?.storageHasSecret === false && out.uiIssue?.works === 200 && out.uiIssue?.row?.project === "ui-project" && out.uiIssue?.row?.application === "ui-application" && out.uiIssue?.row?.tool === "ui-tool",
  // 轮换（M4.4）
  rotateIssuesAndKeepsOldInGrace:
    out.rotate?.exit === 0 &&
    out.rotate?.reloadRequired === false &&
    out.rotate?.added === 1 &&
    out.rotate?.secretLooksRight === true &&
    out.rotate?.newWorks === 200 &&
    out.rotate?.oldStillWorksInGrace === 200 &&
    out.rotate?.oldExpires === "2999-12-31T15:59:59Z" &&
    out.rotate?.inheritedProject === "ui-project" &&
    out.rotate?.inheritedApplication === "ui-application" &&
    out.rotate?.inheritedTool === "ui-tool" &&
    out.rotate?.leakedOldSecret === false,
  rotatePreviewShowsBothOps:
    out.rotate?.previewOk === true &&
    same(out.rotate?.previewOps, ["key.create", "key.set_expiry"]) &&
    out.rotate?.previewReload === false,
  rotateSheetOpensAndCancelsCleanly:
    out.rotateSheet?.hasGraceLabel >= 1 && out.rotateSheet?.hasPreviewButton === true && out.rotateSheet?.cancelLeavesCount === true && out.rotateSheet?.expirySlot === "date-time-picker" && out.rotateSheet?.expiryCalendarOk === true,
  // 零留存
  plaintextLeavesNoTrace: out.zeroTrace?.secrets >= 4 && out.zeroTrace?.allWellFormed === true && ["list", "changes", "adminLog", "gatewayLog"].every((k) => out.zeroTrace?.[k] === false),
  // 老库
  legacyListedWithBlanks:
    out.tempGatewayUp === true &&
    out.tempPlaneUp === true &&
    out.legacy?.gatewaySees?.expires_at === false &&
    out.legacy?.gatewaySees?.default_project_id === true &&
    out.legacy?.listed?.[0]?.id === "legacy-1" &&
    out.legacy?.listed?.[0]?.status === "active" &&
    out.legacy?.listed?.[0]?.hasPrefix === false &&
    out.legacy?.listed?.[0]?.hasCreated === false &&
    out.legacy?.listed?.[0]?.hasSubjectName === false &&
    out.legacy?.usage?.available === false,
  legacyKeyIssuanceBlocked:
    out.legacy?.plain?.exit === 2 &&
    out.legacy?.plain?.hasSecret === false &&
    JSON.stringify(out.legacy?.plain?.errors).includes("缺少新归属列"),
  legacyExpiryBlockedBeforeBinary: out.legacy?.blockedByPlane === true,
  // 网关看得到列、库没有列：管理面放行，二进制按缺列拒绝并指名
  binaryNamesMissingColumn:
    out.tempPlane2Up === true &&
    out.binaryRejects?.status === 200 &&
    out.binaryRejects?.ok === false &&
    JSON.stringify(out.binaryRejects?.errors).includes("virtual_keys.expires_at"),
  // 密钥列表与组织页的「启用中」不算过期密钥
  enabledCountsExcludeExpired:
    out.expiry?.enabledBefore?.keys === 2 &&
    out.expiry?.enabledBefore?.orgs === 3 &&
    out.expiry?.enabledAfter?.keys === 1 &&
    out.expiry?.enabledAfter?.orgs === 2,
  noHorizontalOverflowAt1440: out.tableOverflow !== null && out.tableOverflow.scrollW <= out.tableOverflow.clientW + 1,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
