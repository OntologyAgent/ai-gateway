import { loginAdmin } from "./login-helper.mjs";
// M2.1 / M2.2 / M1.1 / M1.2 的回归：接入方图标与品牌色、接入点的多模态与思考档位、
// 组织的新建 / 改名 / 停用（停用即失败关闭），以及缺展示列的老库。
// 全部走真实链路：界面或接口产出变更文档 → 管理面 → 网关二进制落库。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-display-and-org.mjs
// 身份库里「组织 → 主体 → 密钥」这一串是直接插进去的夹具（密钥签发还没做），只为了拿到一把能通过认证的密钥。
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
const UP_PORT = 18190; // 本机假上游：对任何请求都回 200
const PLANE_PORT = 8796; // 缺展示列的老库另起一个临时管理面
const PLAIN_REG = "/tmp/m21-plain-reg.db";

const PROVIDER = "dsp-show";
const ENDPOINT = "ds-show-1";
const MODEL = "show-model";
const ORG = "org-show";
const ORG_UI = "org-show-ui";
const SUBJECT = "subj-show";
const KEY_ID = "key-show";
const KEY_TEXT = "sk-show-" + crypto.randomBytes(16).toString("hex");
const KEY_HASH = crypto.createHash("sha256").update(KEY_TEXT).digest("hex");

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

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  start("/usr/bin/python3", [path.join(ROOT, "scripts", "probe-upstream.py"), String(UP_PORT), "200", "/tmp/m21-upstream.log"]);
  await sleep(600);

  // 上一轮要是中途失败，测试接入点会留在登记库里：先清掉，这一轮才算是「新建」
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "';");

  // 身份库夹具：组织 → 主体 → 密钥
  runSql(
    KEYS_DB,
    "DELETE FROM virtual_keys WHERE id='" + KEY_ID + "';" +
      "DELETE FROM subjects WHERE id='" + SUBJECT + "';" +
      "DELETE FROM organization_memberships WHERE user_id='" + SUBJECT + "';" +
      "DELETE FROM users WHERE id='" + SUBJECT + "';" +
      "DELETE FROM organizations WHERE id IN ('" + ORG + "', '" + ORG_UI + "');"
  );
  runSql(
    KEYS_DB,
    "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('" + ORG + "', 't1', 'internal', 1, '展示用组织');" +
      "INSERT INTO subjects (id, tenant_id, kind, org_id, enabled) VALUES ('" + SUBJECT + "', 't1', 'person', '" + ORG + "', 1);" +
      "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('" + SUBJECT + "', 't1', 'internal', NULL, NULL, 1, 'active');" +
      "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('" + SUBJECT + "', '" + ORG + "', 'org_member', 1);" +
      "INSERT INTO virtual_keys (id, tenant_id, subject_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('" + KEY_ID + "', 't1', '" + SUBJECT + "', '" + KEY_HASH + "', 1, '" + SUBJECT + "', '" + ORG + "', 0);"
  );

  // 用这把密钥发一次对话请求；返回网关给的状态码
  const chat = async () => {
    const res = await fetch(GW + "/v1/messages", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer " + KEY_TEXT },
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
  const shot = (page, name) => page.screenshot({ path: "/tmp/m21-" + name + ".png" });
  const overflow = (page) =>
    page.evaluate(() => {
      const main = document.querySelector("main");
      return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
    });
  // 业务行怎么找：第一格里写着编号，并且这一行带操作按钮。模型组的表头也带接入点编号，但没有按钮，借此排除。
  // 接入点的编号是加粗的，组织的编号是等宽字体的普通单元格，所以不按标签找，按「第一格含编号」找。
  // 模型组默认折叠（设计 4.5）：找行之前先全部展开
  const expandRows = async (page) => {
    // 数据还没回来时按钮也不在，先等它出现（已展开时它叫「全部收起」，等到超时就跳过）
    const expand = page.getByRole("button", { name: "全部展开" });
    for (let i = 0; i < 24; i++) {
      if ((await expand.count()) > 0) break;
      await page.waitForTimeout(250);
    }
    if ((await expand.count()) > 0) {
      await expand.first().click();
      await page.waitForTimeout(400);
    }
  };
  const findRow = (page, id) =>
    page.evaluate((id) => {
      const row = [...document.querySelectorAll("tr")].find(
        (tr) => tr.innerText.includes(id) && tr.querySelectorAll("button").length > 0
      );
      if (!row) return false;
      row.scrollIntoView({ block: "center" });
      return true;
    }, id);
  // 用 Playwright 的真实点击：页面里的 element.click() 在 React 里偶发不触发抽屉
  const rowAction = async (page, id, label) => {
    await expandRows(page);
    const row = page
      .locator("tr")
      .filter({ hasText: id })
      .filter({ has: page.getByRole("button", { name: label }) })
      .first();
    if ((await row.count()) === 0) throw new Error("页面上找不到这一行：" + id);
    await row.getByRole("button", { name: label }).click();
  };
  const rowText = async (page, id) => {
    await expandRows(page);
    if (!(await findRow(page, id))) return "";
    return page.evaluate((id) => {
      const row = [...document.querySelectorAll("tr")].find(
        (tr) => tr.innerText.includes(id) && tr.querySelectorAll("button").length > 0
      );
      return row?.innerText ?? "";
    }, id);
  };

  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page, BASE);

  // ── 1. 接入方的图标与品牌色 ──
  // 先清空（接入方不存在就等于新建一个不带展示字段的），这样差异一定是「— → 新值」
  await apply(page, [{ op: "provider.upsert", id: PROVIDER, name: "展示用接入方", credential_ref: "DEEPSEEK_API_KEY", enabled: true }], "展示字段回归：先把图标清空");
  const icon = await apply(
    page,
    [{ op: "provider.upsert", id: PROVIDER, name: "展示用接入方", credential_ref: "DEEPSEEK_API_KEY", enabled: true, logo: "zap", logo_color: "#4D6BFE" }],
    "展示字段回归：给接入方配图标与品牌色"
  );
  out.provider = { exit: icon.applied?.exit_code, reload: icon.plan?.reload_required };
  out.providerRow = (await getJson(page, "/api/providers")).providers?.find((p) => p.id === PROVIDER);
  // 同一秒内的记录先后不分，所以按原因文字找，不按「最新一条」找
  const newest = (await getJson(page, "/api/changes?limit=8")).changes?.find((row) => (row.reason ?? "").includes("配图标"));
  out.providerChange = newest && { category: newest.category, diff: newest.changes?.[0]?.diff };

  // 设计 4.5 起接入方不在这页：展示字段在 /providers 的卡片与编辑抽屉里
  await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
  await page.waitForTimeout(800);
  // 接入方卡片里得真的画出图标（兜底的首字方块不是 svg）
  out.providerLogoOnPage = await page.evaluate((id) => {
    const card = [...document.querySelectorAll("article")].find((el) => el.innerText.includes(id));
    return card ? card.querySelectorAll("svg").length : 0;
  }, PROVIDER);
  // 卡片右上角的「⋯」菜单（设计 4.2）：编辑在里面
  const card = page.locator("article").filter({ hasText: PROVIDER }).first();
  await card.getByRole("button", { name: "更多操作 " + PROVIDER }).click();
  await page.getByRole("menuitem", { name: "编辑" }).click();
  await page.getByText("编辑接入方").first().waitFor({ timeout: 10000 });
  await page.waitForTimeout(300);
  out.providerFormText = await page.evaluate(() => document.querySelector('[role="dialog"]')?.innerText ?? "");
  await shot(page, "provider-form-1440");
  await page.getByRole("button", { name: "取消" }).last().click();

  // ── 2. 接入点的三项元数据 ──
  const endpointOp = (effortDefault) => ({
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
    input_modalities: ["text", "image"],
    effort_levels: ["low", "high", "max"],
    effort_default: effortDefault,
  });
  const created = await apply(page, [endpointOp("high")], "展示字段回归：新建带能力登记的接入点");
  out.endpointCreate = { exit: created.applied?.exit_code, reload: created.plan?.reload_required };
  const retuned = await apply(page, [endpointOp("low")], "展示字段回归：只改默认档位");
  out.endpointRetune = { exit: retuned.applied?.exit_code, reload: retuned.plan?.reload_required };

  // 地址、输入模态、思考档位收进了接入方详情（设计 4.5），所以摘要去详情页核对
  await page.goto(BASE + "/providers/" + PROVIDER, { waitUntil: "networkidle" });
  await page.waitForTimeout(900);
  out.endpointRowText = await page.evaluate((id) => {
    const row = [...document.querySelectorAll("tbody tr")].find((tr) => tr.innerText.includes(id));
    return row ? row.innerText.replace(/\n+/g, " | ") : "";
  }, ENDPOINT);
  await shot(page, "provider-detail-1440");
  // 停用/启用与编辑仍在模型与路由页做，回到那一页（默认折叠，rowAction 会先展开）
  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await page.waitForTimeout(600);
  await shot(page, "upstreams-1440");
  await rowAction(page, ENDPOINT, "编辑");
  await page.getByText("编辑接入点").first().waitFor({ timeout: 10000 });
  await page.waitForTimeout(300);
  out.endpointFormText = await page.evaluate(() => document.querySelector('[role="dialog"]')?.innerText ?? "");
  await shot(page, "endpoint-form-1440");
  await page.getByRole("button", { name: "取消" }).last().click();

  // 界面上停用再启用：三项不能被整行替换清掉
  await rowAction(page, ENDPOINT, "停用");
  await confirmDialog(page);
  const afterStop = (await getJson(page, "/api/endpoints")).endpoints?.find((e) => e.id === ENDPOINT);
  await rowAction(page, ENDPOINT, "启用");
  await confirmDialog(page);
  const afterStart = (await getJson(page, "/api/endpoints")).endpoints?.find((e) => e.id === ENDPOINT);
  out.endpointToggle = {
    stopped: afterStop?.enabled === false,
    started: afterStart?.enabled === true,
    kept: [afterStart?.input_modalities, afterStart?.effort_levels, afterStart?.effort_default],
  };

  // ── 3. 组织 ──
  out.keyWorksBeforeDisable = await chat();

  const renamed = await apply(
    page,
    [{ op: "org.upsert", id: ORG, tenant_id: "t1", kind: "internal", enabled: true, name: "展示用组织·已改名" }],
    "组织回归：改名"
  );
  out.orgRename = { exit: renamed.applied?.exit_code, reload: renamed.plan?.reload_required };
  const rekind = await apply(
    page,
    [{ op: "org.upsert", id: ORG, tenant_id: "t1", kind: "external", enabled: true }],
    "组织回归：试图改类型",
    true
  );
  out.orgKindLocked = { status: rekind.plan.status, ok: rekind.plan.ok, errors: rekind.plan.errors };

  await page.goto(BASE + "/organizations", { waitUntil: "networkidle" });
  out.orgPage = {
    title: await page.getByRole("heading", { name: "组织管理" }).count(),
    newButton: await page.getByRole("button", { name: "新建组织" }).count(),
    rows: await page.locator("tr", { hasText: ORG }).count(),
  };
  // 界面上新建一个
  await page.getByRole("button", { name: "新建组织" }).click();
  await page.locator("#org-id").fill(ORG_UI);
  await page.locator("#org-name").fill("界面上建的");
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirmDialog(page);
  out.orgRow = (await getJson(page, "/api/organizations")).organizations?.find((o) => o.id === ORG);
  out.orgUiCreated = (await getJson(page, "/api/organizations")).organizations?.find((o) => o.id === ORG_UI);

  // 界面上停用：确认框先给影响面
  await page.reload({ waitUntil: "networkidle" });
  await rowAction(page, ORG, "停用");
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "停用组织 " + ORG });
  await dialog.getByText(/个主体/).first().waitFor({ timeout: 20000 });
  out.orgImpactText = await dialog.innerText();
  await shot(page, "org-disable-confirm-1440");
  await confirmDialog(page);
  out.afterDisable = await chat();

  await page.reload({ waitUntil: "networkidle" });
  await rowAction(page, ORG, "启用");
  await confirmDialog(page);
  out.afterEnable = await chat();

  await shot(page, "organizations-1440");
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(700);
  await shot(page, "organizations-1280");
  out.overflowOrg1280 = await overflow(page);
  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await page.waitForTimeout(700);
  await shot(page, "upstreams-1280");
  out.overflowUp1280 = await overflow(page);

  // 收尾：测试接入点与接入方是夹具，直接从登记库里删掉，再让网关重新加载
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "'; DELETE FROM providers WHERE id='" + PROVIDER + "';");
  await page.evaluate(() => fetch("/api/gateway/reload", { method: "POST" }));

  // ── 4. 缺展示列的老库 ──
  execFileSync("rm", ["-f", PLAIN_REG]);
  runSql(
    PLAIN_REG,
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);" +
      "INSERT INTO providers VALUES ('px', '老库接入方', 'DEEPSEEK_API_KEY', 1);" +
      "INSERT INTO endpoints VALUES ('ex', 'px', 'm', 'anthropic_messages', 'm', 'https://api.example.com', 'chat', 1, 1, NULL, NULL, NULL);"
  );
  start(
    path.join(ROOT, ".venv", "bin", "uvicorn"),
    ["server.main:app", "--port", String(PLANE_PORT)],
    {
      GATEWAY_BASE_URL: GW,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: PLAIN_REG,
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
    }
  );
  out.planeUp = await waitApi(PLANE_PORT);
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page2, "http://localhost:" + PLANE_PORT);
  const plainOp = (withDisplay) => ({
    op: "endpoint.upsert",
    id: "ex",
    provider_id: "px",
    model_name: "m",
    native_format: "anthropic_messages",
    upstream_model: "m",
    base_url: "https://api.example.com",
    model_kind: "chat",
    priority: 2,
    enabled: true,
    ...(withDisplay ? { input_modalities: ["text", "image"] } : {}),
  });
  out.plainRows = ((await getJson(page2, "/api/endpoints")).endpoints ?? []).map((row) => ({
    id: row.id,
    hasModalities: "input_modalities" in row,
    hasLevels: "effort_levels" in row,
    hasDefault: "effort_default" in row,
  }));
  const withDisplay = await apply(page2, [plainOp(true)], "缺列回归：带模态", true);
  out.plainWithDisplay = { status: withDisplay.plan.status, ok: withDisplay.plan.ok, errors: withDisplay.plan.errors };
  const withoutDisplay = await apply(page2, [plainOp(false)], "缺列回归：不带", true);
  out.plainWithoutDisplay = { status: withoutDisplay.plan.status, token: withoutDisplay.plan.token };
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  try {
    // 中途失败时上面那段收尾没跑到，这里兜底把夹具行删掉
    runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "'; DELETE FROM providers WHERE id='" + PROVIDER + "';");
    runSql(
      KEYS_DB,
      "DELETE FROM virtual_keys WHERE id='" + KEY_ID + "';" +
        "DELETE FROM subjects WHERE id='" + SUBJECT + "';" +
        "DELETE FROM organizations WHERE id IN ('" + ORG + "', '" + ORG_UI + "');"
    );
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
  execFileSync("rm", ["-f", PLAIN_REG]);
}

const checks = {
  providerSaved: out.provider?.exit === 0 && out.providerRow?.logo === "zap" && out.providerRow?.logo_color === "#4D6BFE",
  providerNeedsNoReload:
    out.provider?.reload === false &&
    out.providerChange?.category === "config" &&
    same(out.providerChange?.diff?.logo, [null, "zap"]) &&
    same(out.providerChange?.diff?.logo_color, [null, "#4D6BFE"]),
  providerLogoRendered: out.providerLogoOnPage >= 1,
  providerFormHasPickers: /图标/.test(out.providerFormText ?? "") && /品牌色/.test(out.providerFormText ?? ""),
  endpointSaved: out.endpointCreate?.exit === 0 && out.endpointCreate?.reload === true,
  endpointRetuneNeedsNoReload: out.endpointRetune?.exit === 0 && out.endpointRetune?.reload === false,
  endpointSummaryShown: /文本\+图片/.test(out.endpointRowText ?? "") && /思考 low\/high\/max，默认 low/.test(out.endpointRowText ?? ""),
  endpointFormHasFields: /多模态/.test(out.endpointFormText ?? "") && /思考/.test(out.endpointFormText ?? ""),
  endpointSurvivesToggle:
    out.endpointToggle?.stopped === true &&
    out.endpointToggle?.started === true &&
    same(out.endpointToggle?.kept, [["text", "image"], ["low", "high", "max"], "low"]),
  keyWorksBeforeDisable: out.keyWorksBeforeDisable === 200,
  orgRenamed:
    out.orgRename?.exit === 0 &&
    out.orgRename?.reload === false &&
    out.orgRow?.name === "展示用组织·已改名" &&
    out.orgRow?.enabled === true &&
    out.orgRow?.subject_count === 1 &&
    out.orgRow?.key_count === 1 &&
    out.orgRow?.enabled_key_count === 1,
  orgKindLocked: out.orgKindLocked?.ok === false && JSON.stringify(out.orgKindLocked?.errors).includes("组织类型建好后不可修改"),
  orgPageShown: out.orgPage?.title === 1 && out.orgPage?.newButton === 1 && out.orgPage?.rows >= 1,
  orgCreatedFromPage: out.orgUiCreated?.name === "界面上建的" && out.orgUiCreated?.enabled === true,
  orgImpactShown: /个主体/.test(out.orgImpactText ?? "") && /把密钥/.test(out.orgImpactText ?? ""),
  orgDisableFailsClosed: out.afterDisable === 401,
  orgEnableRestores: out.afterEnable === 200,
  plainDbHidesDisplayKeys:
    (out.plainRows?.length ?? 0) > 0 && out.plainRows.every((row) => !row.hasModalities && !row.hasLevels && !row.hasDefault),
  plainDbRejectsDisplay:
    out.plainWithDisplay?.ok === false &&
    JSON.stringify(out.plainWithDisplay?.errors).includes("endpoints.input_modalities、endpoints.effort_levels、endpoints.effort_default"),
  plainDbAcceptsPlain: out.plainWithoutDisplay?.status === 200 && out.plainWithoutDisplay?.token === true,
  noOverflowAt1280:
    out.overflowOrg1280?.scrollW === out.overflowOrg1280?.clientW &&
    out.overflowUp1280?.scrollW === out.overflowUp1280?.clientW &&
    out.overflowOrg1280?.body <= 1280,
  fixtureCleaned: out.cleaned === true,
};
// 口令不进输出
delete out.providerRow?.credential_ref;
console.log(JSON.stringify({ checks, out }, null, 2));
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
