import { loginAdmin } from "./login-helper.mjs";
// M1.3 的回归：主体的新建 / 改名 / 停用（停用即失败关闭）/ 恢复、建好后不可改、所属组织的三项校验，
// 组织停用后已有主体照常维护，以及缺展示名列的老身份库。
// 全部走真实链路：界面或接口产出变更文档 → 管理面 → 网关二进制落库。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-subjects.mjs
// 身份库里「组织 → 主体 → 密钥」这一串是直接插进去的夹具（密钥签发还没做），只为了拿到能通过认证的密钥。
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
const env = fs.readFileSync(ENV_FILE, "utf8");
// 口令只从环境文件里取，不写进脚本，也不打印
const pick = (name) =>
  (new RegExp("^export " + name + "=(.*)$", "m").exec(env) || [])[1]?.trim().replace(/^['"]|['"]$/g, "") ?? "";
const GATEWAY_ADMIN = pick("GATEWAY_ADMIN_TOKEN");
const BIN = pick("GATEWAY_BIN");

const BASE = "http://localhost:8788";
const GW = "http://127.0.0.1:18080";
const UP_PORT = 18189; // 本机假上游：对任何请求都回 200
const PLANE_PORT = 8795; // 缺展示名列的老身份库另起一个临时管理面
const PLAIN_REG = "/tmp/m13-plain-reg.db";
const PLAIN_KEYS = "/tmp/m13-plain-keys.db";

const PROVIDER = "dsp-sub-show";
const ENDPOINT = "ds-sub-show-1";
const MODEL = "sub-show-model";
const ORG = "org-sub-show";
const ORG_NAME = "主体回归用组织";
const ORG_B = "org-sub-b";
const ORG_OFF = "org-sub-off";
const ORG_T2 = "org-sub-t2";
const SUBJ = "subj-api";
const SUBJ_B = "subj-other";
const SUBJ_NEW = "subj-legacy";
const SUBJ_UI = "subj-ui";
const SUBJ_UI_NAME = "界面上建的主体";
const ORG_IDS = [ORG, ORG_B, ORG_OFF, ORG_T2];
const SUBJ_IDS = [SUBJ, SUBJ_B, SUBJ_NEW, SUBJ_UI];
const KEY_IDS = ["key-sub-1", "key-sub-2", "key-sub-3"];
const KEY_TEXT = "sk-subj-" + crypto.randomBytes(16).toString("hex");
const KEY2_TEXT = "sk-subj-other-" + crypto.randomBytes(16).toString("hex");
const KEY_OFF_TEXT = "sk-subj-off-" + crypto.randomBytes(16).toString("hex");
const sha = (text) => crypto.createHash("sha256").update(text).digest("hex");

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
const runSql = (db, statement) => execFileSync("sqlite3", [db, statement]).toString();
const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);
const quoted = (ids) => ids.map((id) => "'" + id + "'").join(",");
const cleanFixtures = () => {
  // 上一轮要是中途失败，夹具会留下来：先清掉，这一轮才算是「新建」
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "'; DELETE FROM providers WHERE id='" + PROVIDER + "';");
  runSql(
    KEYS_DB,
    "DELETE FROM virtual_keys WHERE id IN (" + quoted(KEY_IDS) + ");" +
      "DELETE FROM subjects WHERE id IN (" + quoted(SUBJ_IDS) + ");" +
      "DELETE FROM organization_memberships WHERE user_id IN (" + quoted(SUBJ_IDS) + ");" +
      "DELETE FROM users WHERE id IN (" + quoted(SUBJ_IDS) + ");" +
      "DELETE FROM organizations WHERE id IN (" + quoted(ORG_IDS) + ");"
  );
};

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  start("/usr/bin/python3", [path.join(ROOT, "scripts", "probe-upstream.py"), String(UP_PORT), "200", "/tmp/m13-upstream.log"]);
  await sleep(600);
  cleanFixtures();

  // 身份库夹具：四个组织（启用 / 另一个启用 / 已停用 / 别的租户）、两个主体、三把密钥。
  // subj-api 名下两把密钥，其中一把是停用的——停用主体的影响面要显示「2 把密钥（1 把启用中）」。
  runSql(
    KEYS_DB,
    "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('" + ORG + "', 't1', 'internal', 1, '" + ORG_NAME + "');" +
      "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('" + ORG_B + "', 't1', 'internal', 1);" +
      "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('" + ORG_OFF + "', 't1', 'internal', 0);" +
      "INSERT INTO organizations (id, tenant_id, kind, enabled) VALUES ('" + ORG_T2 + "', 't2', 'external', 1);" +
      "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('" + SUBJ + "', 't1', 'person', '" + ORG + "', 1);" +
      "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('" + SUBJ_B + "', 't1', 'person', '" + ORG + "', 1);" +
      "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('" + SUBJ + "', 't1', 'internal', NULL, NULL, 1, 'active');" +
      "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('" + SUBJ_B + "', 't1', 'internal', NULL, NULL, 1, 'active');" +
      "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" + SUBJ + "', '" + ORG + "', 'org_member', 1);" +
      "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" + SUBJ_B + "', '" + ORG + "', 'org_member', 1);" +
      "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-sub-1', 't1', '" + SUBJ + "', '" + sha(KEY_TEXT) + "', 1, '" + SUBJ + "', '" + ORG + "', 0);" +
      "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-sub-2', 't1', '" + SUBJ + "', '" + sha(KEY_OFF_TEXT) + "', 0, '" + SUBJ + "', '" + ORG + "', 0);" +
      "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-sub-3', 't1', '" + SUBJ_B + "', '" + sha(KEY2_TEXT) + "', 1, '" + SUBJ_B + "', '" + ORG + "', 0);"
  );

  // 用这把密钥发一次对话请求；返回网关给的状态码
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
  // 走管理面的预览 → 应用（与界面同一个入口）。planOnly 为真时只预览
  const apply = (page, ops, reason, planOnly = false) =>
    page.evaluate(
      async ({ ops, reason, planOnly }) => {
        const post = (url, body) =>
          fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(async (r) => ({
            status: r.status,
            body: await r.json(),
          }));
        const plan = await post("/api/change/plan", { ops, reason });
        // 校验没过时管理面回的是 200，原因在报告里（界面上显示成「校验没通过」）
        if (planOnly || !plan.body.change_token) {
          return { plan: { status: plan.status, ok: plan.body.report?.ok, errors: plan.body.report?.errors ?? plan.body.detail, token: !!plan.body.change_token } };
        }
        const applied = await post("/api/change/apply", { change_token: plan.body.change_token });
        return {
          plan: { status: plan.status, reload_required: plan.body.report?.reload_required },
          applied: applied.body,
        };
      },
      { ops, reason, planOnly }
    );
  const getJson = (page, url) => page.evaluate((u) => fetch(u).then((r) => r.json()), url);
  const subjectOf = async (page, id) => (await getJson(page, "/api/subjects")).subjects?.find((s) => s.id === id);
  // 等预览确认框变成可确认，点「确认并应用」，等它报「已落库」，再点「完成」
  const confirmDialog = async (page) => {
    const button = page.getByRole("button", { name: "确认并应用" });
    await button.waitFor({ state: "visible", timeout: 20000 });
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
  const shot = (page, name) => page.screenshot({ path: "/tmp/m13-" + name + ".png" });
  const overflow = (page) =>
    page.evaluate(() => {
      const main = document.querySelector("main");
      return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
    });
  // 业务行怎么找：第一格里写着编号，并且这一行带操作按钮
  const findRow = (page, id) =>
    page.evaluate((id) => {
      const row = [...document.querySelectorAll("tr")].find(
        (tr) => (tr.cells[0]?.innerText ?? "").includes(id) && tr.querySelectorAll("button").length > 0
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
          (tr) => (tr.cells[0]?.innerText ?? "").includes(id) && tr.querySelectorAll("button").length > 0
        );
        [...(row?.querySelectorAll("button") ?? [])].find((b) => b.textContent?.trim() === label)?.click();
      },
      { id, label }
    );
  };

  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page, BASE);

  // 对话请求要能到达上游：登记一个指向假上游的接入点（应用后管理面会自动重载）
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
  await apply(page, [{ op: "provider.upsert", id: PROVIDER, name: "主体回归用接入方", credential_ref: "DEEPSEEK_API_KEY", enabled: true }], "主体回归：接入方");
  await apply(page, [endpointOp], "主体回归：接入点");
  await sleep(800);
  out.keyAtStart = await chat(KEY_TEXT);

  // ── 1. 接口：新建带展示名的主体、改名 ──
  const created = await apply(
    page,
    [{ op: "subject.upsert", id: SUBJ_NEW, tenant_id: "t1", kind: "agent", org_id: ORG, enabled: true, name: "接口建的服务" }],
    "主体回归：接口新建"
  );
  out.create = { exit: created.applied?.exit_code, reload: created.plan?.reload_required };
  out.createdRow = await subjectOf(page, SUBJ_NEW);
  const renamed = await apply(
    page,
    [{ op: "subject.upsert", id: SUBJ, tenant_id: "t1", kind: "person", org_id: ORG, enabled: true, name: "接口改的名" }],
    "主体回归：改名"
  );
  out.rename = { exit: renamed.applied?.exit_code, reload: renamed.plan?.reload_required };
  out.renamedRow = await subjectOf(page, SUBJ);
  // 同一秒内的记录先后不分，所以按原因文字找，不按「最新一条」找
  const newest = (await getJson(page, "/api/changes?limit=8")).changes?.find((row) => (row.reason ?? "").includes("主体回归：改名"));
  out.change = newest && { category: newest.category, scope: newest.scope, diff: newest.changes?.[0]?.diff };

  // ── 2. 预览阶段的拒绝：建好后不可改、所属组织的三项校验、形状 ──
  const base = { op: "subject.upsert", kind: "person", org_id: ORG, enabled: true };
  const reject = async (ops, label, needle) => {
    const result = await apply(page, ops, "主体回归：" + label, true);
    out[label] = { status: result.plan.status, ok: result.plan.ok, errors: result.plan.errors };
    return result.plan.ok === false && JSON.stringify(result.plan.errors).includes(needle);
  };
  out.rejections = {
    orgMissing: await reject([{ ...base, id: "subj-x", org_id: "org-nope" }], "orgMissing", "所属组织不存在"),
    orgDisabled: await reject([{ ...base, id: "subj-x", org_id: ORG_OFF }], "orgDisabled", "所属组织已停用"),
    kindLocked: await reject([{ ...base, id: SUBJ, kind: "agent" }], "kindLocked", "主体类型建好后不可修改"),
    orgLocked: await reject([{ ...base, id: SUBJ, org_id: ORG_B }], "orgLocked", "主体所属组织建好后不可改"),
    badKind: await reject([{ ...base, id: "subj-x", kind: "service" }], "badKind", "主体类型非法"),
    badId: await reject([{ ...base, id: "Sub 1" }], "badId", "主体 id 非法"),
    blankName: await reject([{ ...base, id: "subj-x", name: "   " }], "blankName", "不能是空白"),
    disableMissing: await reject([{ op: "subject.disable", id: "subj-nope" }], "disableMissing", "主体不存在"),
    longName: await reject([{ ...base, id: "subj-x", name: "长".repeat(65) }], "longName", "主体展示名最长"),
    chineseId: await reject([{ ...base, id: "主体一" }], "chineseId", "主体 id 非法"),
  };
  out.afterRejections = await subjectOf(page, SUBJ);
  out.listRow = out.afterRejections;

  // ── 3. 组织停用：名下密钥失败关闭；已有的主体照常改名、停用、恢复 ──
  const off = await apply(page, [{ op: "org.disable", id: ORG }], "主体回归：停用组织");
  out.orgOff = { exit: off.applied?.exit_code };
  out.keyWhileOrgOff = await chat(KEY_TEXT);
  const renameUnderOff = await apply(
    page,
    [{ ...base, id: SUBJ, name: "组织停用时改的名" }],
    "主体回归：组织停用时改名"
  );
  const disableUnderOff = await apply(page, [{ op: "subject.disable", id: SUBJ }], "主体回归：组织停用时停用主体");
  const restoreUnderOff = await apply(page, [{ ...base, id: SUBJ }], "主体回归：组织停用时恢复主体");
  out.underDisabledOrg = {
    rename: renameUnderOff.applied?.exit_code,
    disable: disableUnderOff.applied?.exit_code,
    restore: restoreUnderOff.applied?.exit_code,
  };
  const on = await apply(
    page,
    [{ op: "org.upsert", id: ORG, kind: "internal", enabled: true, name: ORG_NAME }],
    "主体回归：恢复组织"
  );
  out.orgOn = { exit: on.applied?.exit_code };
  out.keyAfterOrgOn = await chat(KEY_TEXT);

  // ── 4. 界面：主体管理页 ──
  await page.goto(BASE + "/subjects", { waitUntil: "networkidle" });
  await page.waitForTimeout(800);
  out.page = {
    title: await page.getByRole("heading", { name: "主体管理" }).count(),
    newButton: await page.getByRole("button", { name: "新建主体" }).count(),
    rows: await page.locator("tr", { hasText: SUBJ }).count(),
  };
  // 表头左侧的标签「主体」不能被右侧的提示挤成竖排（1440、右侧 Agent 面板打开时主区只有 750 像素）
  out.headerLabel = await page.evaluate(() => {
    const span = [...document.querySelectorAll("span")].find(
      (s) => s.textContent?.trim() === "主体" && s.nextElementSibling?.classList.contains("text-faint")
    );
    if (!span) return null;
    const box = span.getBoundingClientRect();
    return { w: Math.round(box.width), h: Math.round(box.height) };
  });

  // 界面上新建一个：选一个启用中的组织
  await page.getByRole("button", { name: "新建主体" }).click();
  await page.locator("#subject-id").fill(SUBJ_UI);
  // 组织下拉只列启用中的组织：已停用的那个不该出现
  await page.locator("#subject-org").waitFor({ timeout: 10000 });
  await page.locator("#subject-org").click();
  await page.getByRole("option").first().waitFor({ timeout: 10000 });
  out.orgOptions = await page.getByRole("option").allInnerTexts();
  await page.getByRole("option", { name: new RegExp(ORG_NAME) }).click();
  await page.locator("#subject-name").fill(SUBJ_UI_NAME);
  await page.waitForTimeout(300);
  out.newFormText = await page.evaluate(() => document.querySelector('[role="dialog"]')?.innerText ?? "");
  await shot(page, "subject-form-1440");
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirmDialog(page);
  out.uiCreated = await subjectOf(page, SUBJ_UI);

  // 编辑：建好后不可改的字段只读
  await rowAction(page, SUBJ, "编辑");
  await page.getByText("编辑主体").first().waitFor({ timeout: 10000 });
  await page.waitForTimeout(300);
  // 编号、所属组织、类型三个建好后不可改，编辑时都要是只读
  out.editForm = {
    id: await page.locator("#subject-id").isDisabled(),
    org: await page.locator("#subject-org").isDisabled(),
    kind: await page.locator('[role="dialog"] [role="combobox"]').first().isDisabled(),
    text: await page.evaluate(() => document.querySelector('[role="dialog"]')?.innerText ?? ""),
  };
  await shot(page, "subject-edit-1440");
  await page.getByRole("button", { name: "取消" }).last().click();

  // 界面上停用：确认框先给影响面；停用后名下密钥 401，同一组织下另一个主体不受影响
  out.keyBeforeDisable = await chat(KEY_TEXT);
  await page.reload({ waitUntil: "networkidle" });
  await rowAction(page, SUBJ, "停用");
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "停用主体 " + SUBJ });
  await dialog.getByText(/把密钥/).first().waitFor({ timeout: 20000 });
  out.impactText = await dialog.innerText();
  await shot(page, "subject-disable-confirm-1440");
  await confirmDialog(page);
  out.afterDisable = await chat(KEY_TEXT);
  out.otherKeyAfterDisable = await chat(KEY2_TEXT);
  out.disabledRow = await subjectOf(page, SUBJ);

  // 给停用的主体改展示名：只是改名，确认框不得说「恢复后立即恢复认证」。看完就取消，不落库
  // （上一步经接口恢复主体时没带展示名，整行替换已经把它清空了——这是写入端定好的口径，界面的恢复总会带）
  out.nameBeforeCancelledEdit = (await subjectOf(page, SUBJ))?.name ?? null;
  await page.reload({ waitUntil: "networkidle" });
  await rowAction(page, SUBJ, "编辑");
  await page.getByText("编辑主体").first().waitFor({ timeout: 10000 });
  await page.locator("#subject-name").fill("停用时改的名");
  await page.getByRole("button", { name: "预览变更" }).click();
  const editDialog = page.locator('[role="dialog"]').filter({ hasText: "编辑主体 " + SUBJ });
  await editDialog.getByText(/把密钥/).first().waitFor({ timeout: 20000 });
  out.editDisabledText = await editDialog.innerText();
  await shot(page, "subject-edit-disabled-1440");
  await editDialog.getByRole("button", { name: "取消" }).click();
  await page.waitForTimeout(500);
  out.nameAfterCancelledEdit = (await subjectOf(page, SUBJ))?.name ?? null;

  // 界面上恢复：确认框给出会回来的把数；确认后立刻恢复
  await page.reload({ waitUntil: "networkidle" });
  await rowAction(page, SUBJ, "恢复");
  const restoreDialog = page.locator('[role="dialog"]').filter({ hasText: "恢复主体 " + SUBJ });
  await restoreDialog.getByText(/把密钥/).first().waitFor({ timeout: 20000 });
  out.restoreText = await restoreDialog.innerText();
  await confirmDialog(page);
  out.afterEnable = await chat(KEY_TEXT);

  await shot(page, "subjects-1440");
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(700);
  await shot(page, "subjects-1280");
  out.overflow1280 = await overflow(page);

  // 收尾：测试接入点与接入方是夹具，直接从登记库里删掉，再让网关重新加载
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "'; DELETE FROM providers WHERE id='" + PROVIDER + "';");
  await page.evaluate(() => fetch("/api/gateway/reload", { method: "POST" }));

  // ── 5. 缺展示名列的老身份库 ──
  execFileSync("rm", ["-f", PLAIN_REG, PLAIN_KEYS]);
  runSql(
    PLAIN_REG,
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);" +
      "INSERT INTO providers VALUES ('px', '老库接入方', 'DEEPSEEK_API_KEY', 1);" +
      "INSERT INTO endpoints VALUES ('ex', 'px', 'm', 'anthropic_messages', 'm', 'https://api.example.com', 'chat', 1, 1, NULL, NULL, NULL);"
  );
  runSql(
    PLAIN_KEYS,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);" +
      "INSERT INTO organizations VALUES ('o1', 't1', 'internal', 1);" +
      "INSERT INTO subjects VALUES ('u1', 't1', 'person', 'o1', 1);"
  );
  start(
    path.join(ROOT, ".venv", "bin", "uvicorn"),
    ["server.main:app", "--port", String(PLANE_PORT)],
    {
      GATEWAY_BASE_URL: GW,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: PLAIN_REG,
      GATEWAY_KEYS_SQLITE_PATH: PLAIN_KEYS,
    }
  );
  out.planeUp = await waitApi(PLANE_PORT);
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page2, "http://localhost:" + PLANE_PORT);
  await page2.goto("http://localhost:" + PLANE_PORT + "/subjects", { waitUntil: "networkidle" });
  await page2.waitForTimeout(800);
  out.planePage = {
    title: await page2.getByRole("heading", { name: "主体管理" }).count(),
    noNameNote: /还没有展示名/.test(await page2.evaluate(() => document.querySelector("main")?.innerText ?? "")),
  };
  out.plainRows = ((await getJson(page2, "/api/subjects")).subjects ?? []).map((row) => ({
    id: row.id,
    hasName: "name" in row,
    hasOrgName: "org_name" in row,
    keys: row.key_count,
  }));
  const plainBase = { op: "subject.upsert", tenant_id: "t1", kind: "agent", org_id: "o1", enabled: true };
  const withName = await apply(page2, [{ ...plainBase, id: "u-named", name: "起个名" }], "缺列回归：带展示名", true);
  out.plainWithName = { status: withName.plan.status, ok: withName.plan.ok, errors: withName.plan.errors };
  const withoutName = await apply(page2, [{ ...plainBase, id: "u-plain" }], "缺列回归：不带展示名");
  out.plainWithoutName = { exit: withoutName.applied?.exit_code, reload: withoutName.plan?.reload_required };
  out.plainCreated = ((await getJson(page2, "/api/subjects")).subjects ?? []).find((row) => row.id === "u-plain");
  // 没有展示名列时，界面的新建表单不收展示名
  await page2.getByRole("button", { name: "新建主体" }).click();
  await page2.getByText("新建主体").first().waitFor({ timeout: 10000 });
  await page2.waitForTimeout(400);
  out.plainFormHasName = await page2.locator("#subject-name").count();
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  try {
    // 中途失败时上面那段收尾没跑到，这里兜底把夹具行删掉
    cleanFixtures();
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
  execFileSync("rm", ["-f", PLAIN_REG, PLAIN_KEYS]);
}

const checks = {
  keyWorksAtStart: out.keyAtStart === 200,
  subjectCreated:
    out.create?.exit === 0 &&
    out.create?.reload === false &&
    out.createdRow?.name === "接口建的服务" &&
    out.createdRow?.kind === "agent" &&
    out.createdRow?.enabled === true &&
    out.createdRow?.org_id === ORG,
  subjectRenamed: out.rename?.exit === 0 && out.rename?.reload === false && out.renamedRow?.name === "接口改的名",
  changeIsPermission:
    out.change?.category === "permission" &&
    same(out.change?.diff?.name, [null, "接口改的名"]) &&
    // 主体类变更的数据范围记成主体所在的组织
    same(out.change?.scope, [ORG]),
  listJoinsOrgAndCountsKeys:
    out.listRow?.key_count === 2 &&
    out.listRow?.enabled_key_count === 1 &&
    out.listRow?.org_name === ORG_NAME &&
    out.listRow?.org_kind === "internal",
  rejectionsAllCaught: Object.values(out.rejections ?? {}).every((ok) => ok === true),
  dataUntouchedByRejections:
    out.afterRejections?.kind === "person" &&
    out.afterRejections?.org_id === ORG &&
    out.afterRejections?.enabled === true,
  orgDisableFailsClosed: out.orgOff?.exit === 0 && out.keyWhileOrgOff === 401 && out.orgOn?.exit === 0 && out.keyAfterOrgOn === 200,
  existingSubjectIgnoresOrgState:
    out.underDisabledOrg?.rename === 0 && out.underDisabledOrg?.disable === 0 && out.underDisabledOrg?.restore === 0,
  pageShown: out.page?.title === 1 && out.page?.newButton === 1 && out.page?.rows >= 1,
  newFormHasOrgAndName: /所属组织/.test(out.newFormText ?? "") && /展示名/.test(out.newFormText ?? ""),
  // 单行文字大约 18 到 20 像素高；折成两行是 37 像素左右
  headerLabelStaysOnOneLine: out.headerLabel !== null && out.headerLabel.h < 30,
  createdFromPage:
    out.uiCreated?.name === SUBJ_UI_NAME &&
    out.uiCreated?.org_id === ORG &&
    out.uiCreated?.kind === "person" &&
    out.uiCreated?.enabled === true,
  editFormLocksFields:
    out.editForm?.id === true &&
    out.editForm?.org === true &&
    out.editForm?.kind === true &&
    /所属组织建好后不可改/.test(out.editForm?.text ?? ""),
  dropdownHidesDisabledOrgs:
    (out.orgOptions?.length ?? 0) > 0 &&
    out.orgOptions.some((text) => text.includes(ORG)) &&
    !out.orgOptions.some((text) => text.includes(ORG_OFF)),
  impactShown:
    /名下 2 把密钥（1 把启用中）/.test(out.impactText ?? "") && /立即认证失败/.test(out.impactText ?? ""),
  editDisabledIsNotCalledRestore:
    /主体的改动不需要重载/.test(out.editDisabledText ?? "") && !/恢复后/.test(out.editDisabledText ?? ""),
  cancelledEditChangedNothing: out.nameAfterCancelledEdit === out.nameBeforeCancelledEdit,
  restoreImpactShown:
    /名下 2 把密钥（1 把启用中）/.test(out.restoreText ?? "") && /恢复后其中启用中的密钥立即恢复认证/.test(out.restoreText ?? ""),
  disabledRowCountsNoEnabledKey:
    // 列表里的「启用中」与组织页同一口径：主体停用后，名下那把启用的密钥也不再算启用中
    out.disabledRow?.enabled === false && out.disabledRow?.enabled_key_count === 0 && out.disabledRow?.key_count === 2,
  disableFailsClosed: out.keyBeforeDisable === 200 && out.afterDisable === 401 && out.disabledRow?.enabled === false,
  otherSubjectUntouched: out.otherKeyAfterDisable === 200,
  enableRestores: out.afterEnable === 200,
  plainDbHidesName:
    out.planePage?.title === 1 &&
    (out.plainRows?.length ?? 0) > 0 &&
    out.plainRows.every((row) => !row.hasName && !row.hasOrgName),
  plainFormDropsName: out.plainFormHasName === 0,
  plainDbRejectsName: out.plainWithName?.ok === false && JSON.stringify(out.plainWithName?.errors).includes("subjects.name"),
  plainDbAcceptsPlain:
    out.plainWithoutName?.exit === 0 && out.plainWithoutName?.reload === false && out.plainCreated?.kind === "agent",
  noOverflowAt1280: out.overflow1280?.scrollW === out.overflow1280?.clientW && out.overflow1280?.body <= 1280,
  fixtureCleaned: out.cleaned === true,
};
console.log(JSON.stringify({ checks, out }, null, 2));
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
