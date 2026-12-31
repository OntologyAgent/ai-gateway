// V1.1 阶段 2：模型别名与接入点绑价端到端回归（真实 uvicorn + 临时管理库 / 登记库 + Playwright）。
// 覆盖：管理库 v8 读写接口与权限 → 别名三段映射 / 停用不参与判价 → 接入点绑价优先与回退 → 试算返回 lookup 轨迹
// → 价格表页三个页签（价格条目 / 模型别名 / 接入点绑价）、新建 / 停用 / 绑定 / 解绑表单与二次认证 → 1280 宽度无横向溢出。
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { chromium } from "./browser-runtime.mjs";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { unreachableUrl, nowAnchor, utcSeconds, HOUR_MS, DAY_MS } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const WORK = createTempDir("agw-lookup-");
const ADMIN_DB = path.join(WORK, "admin.db");
const REGISTRY_DB = path.join(WORK, "reg.db");
const LOG_FILE = path.join(WORK, "admin.log");
const PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "lookup-regress-" + crypto.randomBytes(8).toString("hex");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// 相对当前时刻生成价格生效时间与试算时点，不硬编码绝对日期。
const ANCHOR = nowAnchor();
const PAST_AT = utcSeconds(ANCHOR - 30 * DAY_MS);
const SIM_AT = utcSeconds(ANCHOR - HOUR_MS);
const logFd = fs.openSync(LOG_FILE, "a");
process.env.ADMIN_DB = ADMIN_DB;

function setupRegistry() {
  const sql = [
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT, enabled INTEGER NOT NULL DEFAULT 1);",
    "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT, upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER, enabled INTEGER, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);",
    "INSERT INTO providers (id, name, credential_ref, enabled) VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1);",
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ds-1', 'deepseek', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash', 'https://api.deepseek.com', 'chat', 10, 1);",
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('ds-2', 'deepseek', 'deepseek-v4-pro', 'openai_chat', 'deepseek-v4-pro', 'https://api.deepseek.com', 'chat', 20, 1);",
  ].join("\n");
  execFileSync("sqlite3", [REGISTRY_DB, sql]);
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
      GATEWAY_BIN: "",
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: "",
      GATEWAY_USAGE_SQLITE_PATH: "",
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
    },
  });
  children.push(child);
  return child;
}

async function waitHealth() {
  for (let i = 0; i < 100; i++) {
    try {
      const r = await fetch(BASE + "/api/health");
      if (r.ok) {
        const body = await r.json();
        if (body.admin_db_ready === true) return body;
      }
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来");
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

let browser;
try {
  setupRegistry();
  startServer();
  await waitHealth();

  browser = await chromium.launch({ channel: "chrome" });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  const getJson = (url) =>
    page.evaluate((u) => fetch(u).then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) })), url);
  const postJson = (url, body, headers = {}) =>
    page.evaluate(
      ({ url, body, headers }) =>
        fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...headers },
          body: JSON.stringify(body),
        }).then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) })),
      { url, body, headers }
    );
  const plan = async (ops, reason = "别名绑价回归") => {
    const res = await postJson("/api/change/plan", { ops, reason });
    return {
      status: res.status,
      body: res.body,
      report: res.body.report ?? {},
      errors: (res.body.report?.errors ?? []).join("；") || res.body.detail || res.body.error || "",
    };
  };
  const reauth = async (token) => {
    const res = await postJson("/api/auth/reauth", { password: TEST_PASSWORD, change_token: token });
    return String(res.body.reauth_token || "");
  };
  const apply = async (token, proof = "") => {
    const res = await postJson("/api/change/apply", { change_token: token }, proof ? { "X-Reauth-Token": proof } : {});
    return { status: res.status, body: res.body };
  };
  const applyWithReauth = async (ops, reason = "别名绑价回归") => {
    const planned = await plan(ops, reason);
    if (!planned.body.change_token) return { planned, applied: null };
    let proof = "";
    if (planned.body.reauth?.required) proof = await reauth(planned.body.change_token);
    if (planned.body.reauth?.required && !proof) return { planned, applied: null, proof };
    const applied = await apply(planned.body.change_token, proof);
    return { planned, applied, proof };
  };

  // ── 1. 通过变更文档创建价格、别名、接入点绑价 ─────────────────
  const priceId = "dk-flash-price";
  const aliasName = "deepseek-v4-flash";
  const priceOp = {
    op: "price.publish",
    id: priceId,
    provider_id: "deepseek",
    model: "deepseek-flash",
    native_format: "anthropic_messages",
    currency: "USD",
    input_price_micros: 300000,
    output_price_micros: 1200000,
    cache_read_price_micros: 6000,
    effective_from: PAST_AT,
    note: "基础价",
  };
  const aliasOp = {
    op: "model_alias.upsert",
    alias: aliasName,
    actual_model: "DeepSeek-V4.1-Flash",
    price_model: "deepseek-flash",
    enabled: true,
    note: "旧名",
  };
  const bindingOp = {
    op: "endpoint_price_binding.upsert",
    endpoint_id: "ds-1",
    price_id: priceId,
    note: "固定按 Anthropic 面计费",
  };
  const p1 = await applyWithReauth([priceOp], "别名绑价回归：价格");
  assert(p1.applied?.body?.exit_code === 0, "价格发布应成功");
  const a1 = await applyWithReauth([aliasOp], "别名绑价回归：别名");
  assert(a1.planned.body.reauth?.required === true && a1.applied?.body?.exit_code === 0, "别名写入应要求二次认证并成功");
  const b1 = await applyWithReauth([bindingOp], "别名绑价回归：绑价");
  assert(b1.planned.body.reauth?.required === true && b1.applied?.body?.exit_code === 0, "接入点绑价应要求二次认证并成功");

  // ── 2. 只读接口与试算 lookup 轨迹 ─────────────────────────────
  const aliasesApi = await getJson("/api/pricing/aliases");
  const aliasRow = (aliasesApi.body.aliases ?? []).find((row) => row.alias === aliasName);
  const bindingsApi = await getJson("/api/pricing/endpoint-bindings");
  const bindingRow = (bindingsApi.body.bindings ?? []).find((row) => row.endpoint_id === "ds-1");
  const simAlias = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek",
    model: aliasName,
    native_format: "anthropic_messages",
    ts: SIM_AT,
    usage: { input_tokens: 1000, output_tokens: 500 },
  });
  const simBound = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek",
    model: aliasName,
    native_format: "anthropic_messages",
    endpoint_id: "ds-1",
    ts: SIM_AT,
    usage: { input_tokens: 1000, output_tokens: 500 },
  });
  const simUnpriced = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek",
    model: "no-such-alias",
    native_format: "anthropic_messages",
    ts: SIM_AT,
    usage: { input_tokens: 10 },
  });
  assert(aliasesApi.status === 200 && aliasRow && aliasRow.enabled === true && aliasRow.price_model === "deepseek-flash", "别名读接口应返回新建别名");
  assert(
    bindingsApi.status === 200 && bindingsApi.body.registry_available === true && bindingRow &&
      bindingRow.endpoint?.model_name === "deepseek-flash" && bindingRow.price?.latest_version === 1 && bindingRow.stale === false,
    "绑价读接口应补全接入点与价格摘要"
  );
  assert(
    simAlias.status === 200 && simAlias.body.lookup?.criterion === "provider_model_format" &&
      simAlias.body.lookup?.alias_applied === true && simAlias.body.lookup?.actual_model === "DeepSeek-V4.1-Flash" &&
      simAlias.body.lookup?.price_model === "deepseek-flash" && simAlias.body.status === "priced",
    "试算应经别名换算后按模型 / 服务商 / 协议面命中价格"
  );
  assert(
    simBound.body.lookup?.criterion === "endpoint_binding" && simBound.body.lookup?.bound_price_id === priceId,
    "带接入点时试算应优先命中接入点绑价"
  );
  assert(simUnpriced.status === 200 && simUnpriced.body.lookup?.criterion === "unpriced" && simUnpriced.body.status === "unpriced", "未命中模型应判未计价");

  // ── 3. 页面：三个页签、别名新建 / 停用、绑价新建 / 解绑、二次认证 ──
  await page.goto(BASE + "/prices", { waitUntil: "networkidle" });
  await page.locator("tr", { hasText: priceId }).first().waitFor({ timeout: 20000 });
  const tabTexts = await page.locator('[role="tab"]').allInnerTexts();
  assert(tabTexts.some((t) => t.includes("价格条目")) && tabTexts.some((t) => t.includes("模型别名")) && tabTexts.some((t) => t.includes("接入点绑价")), "价格表页应有三个页签");

  await page.locator('[data-testid="prices-tab-aliases"]').click();
  await page.locator("tr", { hasText: aliasName }).first().waitFor({ timeout: 12000 });
  const aliasListText = await page.locator("main").innerText();
  assert(aliasListText.includes("DeepSeek-V4.1-Flash") && aliasListText.includes("deepseek-flash"), "别名列表应显示实际模型与计价模型");

  await page.locator('[data-testid="pricing-new-button"]').click();
  await page.getByRole("heading", { name: "新建模型别名" }).waitFor({ timeout: 12000 });
  await page.locator("#alias-alias").fill("ui-alias");
  await page.locator("#alias-actual").fill("ui-actual");
  await page.locator("#alias-price-model").fill("deepseek-flash");
  await page.locator("#alias-note").fill("界面新增");
  await page.getByRole("button", { name: "预览变更" }).click();
  const aliasDialog = page.locator('[role="dialog"]').filter({ hasText: "新建模型别名 ui-alias" });
  await aliasDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const aliasReview = await aliasDialog.innerText();
  assert(aliasReview.includes("不涉及（这份变更维护的是模型别名或接入点绑价）") && aliasReview.includes("不需要重载"), "别名确认框应说明模型影响与无需重载");
  await aliasDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await aliasDialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done1 = page.getByRole("button", { name: "完成" });
  if (await done1.count()) await done1.first().click();
  await page.waitForTimeout(500);
  const afterAliasCreate = (await getJson("/api/pricing/aliases")).body.aliases ?? [];
  const uiAlias = afterAliasCreate.find((row) => row.alias === "ui-alias");
  assert(uiAlias && uiAlias.enabled === true && uiAlias.actual_model === "ui-actual" && uiAlias.price_model === "deepseek-flash", "界面新建别名应落库");
  await page.locator("tr", { hasText: "ui-alias" }).first().waitFor({ timeout: 12000 });

  await page.locator('[data-testid="alias-toggle-ui-alias"]').click();
  const toggleDialog = page.locator('[role="dialog"]').filter({ hasText: "停用模型别名 ui-alias" });
  await toggleDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  await toggleDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await toggleDialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done2 = page.getByRole("button", { name: "完成" });
  if (await done2.count()) await done2.first().click();
  await page.waitForTimeout(500);
  const afterDisable = (await getJson("/api/pricing/aliases")).body.aliases ?? [];
  const disabledAlias = afterDisable.find((row) => row.alias === "ui-alias");
  assert(disabledAlias && disabledAlias.enabled === false, "界面停用别名应落库");
  const uiDisabledRowText = await page.locator("tr", { hasText: "ui-alias" }).first().innerText();
  assert(uiDisabledRowText.includes("停用") && uiDisabledRowText.includes("启用"), "停用后列表应显示停用状态与启用按钮");
  const simDisabled = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek",
    model: "ui-alias",
    native_format: "anthropic_messages",
    ts: SIM_AT,
    usage: { input_tokens: 10 },
  });
  assert(simDisabled.body.lookup?.criterion === "unpriced" && simDisabled.body.lookup?.alias_applied === false, "停用别名不应参与判价");

  await page.locator('[data-testid="prices-tab-bindings"]').click();
  await page.locator("tr", { hasText: "ds-1" }).first().waitFor({ timeout: 12000 });
  const bindingListText = await page.locator("main").innerText();
  assert(bindingListText.includes("ds-1") && bindingListText.includes("deepseek-flash") && bindingListText.includes(priceId), "绑价列表应显示接入点与价格摘要");

  await page.locator('[data-testid="pricing-new-button"]').click();
  await page.getByRole("heading", { name: "绑定接入点价格" }).waitFor({ timeout: 12000 });
  await page.locator("#binding-endpoint").click();
  await page.getByRole("option", { name: /ds-2/ }).first().click();
  await page.locator("#binding-price").click();
  await page.getByRole("option", { name: new RegExp(priceId) }).first().click();
  await page.locator("#binding-note").fill("界面绑定");
  await page.getByRole("button", { name: "预览变更" }).click();
  const bindDialog = page.locator('[role="dialog"]').filter({ hasText: "绑定接入点价格 ds-2" });
  await bindDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const bindReview = await bindDialog.innerText();
  assert(bindReview.includes("不涉及（这份变更维护的是模型别名或接入点绑价）") && bindReview.includes("不需要重载"), "绑价确认框应说明模型影响与无需重载");
  await bindDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await bindDialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done3 = page.getByRole("button", { name: "完成" });
  if (await done3.count()) await done3.first().click();
  await page.waitForTimeout(500);
  const afterBinding = (await getJson("/api/pricing/endpoint-bindings")).body.bindings ?? [];
  const ds2 = afterBinding.find((row) => row.endpoint_id === "ds-2");
  assert(ds2 && ds2.price_id === priceId && ds2.note === "界面绑定", "界面绑定接入点应落库");
  await page.locator("tr", { hasText: "ds-2" }).first().waitFor({ timeout: 12000 });

  await page.locator('[data-testid="binding-remove-ds-2"]').click();
  const removeDialog = page.locator('[role="dialog"]').filter({ hasText: "解除接入点价格绑定 · ds-2" });
  await removeDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  await removeDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await removeDialog.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const done4 = page.getByRole("button", { name: "完成" });
  if (await done4.count()) await done4.first().click();
  await page.waitForTimeout(500);
  const afterRemove = (await getJson("/api/pricing/endpoint-bindings")).body.bindings ?? [];
  assert(!afterRemove.some((row) => row.endpoint_id === "ds-2") && afterRemove.some((row) => row.endpoint_id === "ds-1"), "界面解绑应只移除目标接入点");

  // ── 4. 1280 宽度三个页签无横向溢出（先收起右侧 Agent 面板，窄屏下它会以 Sheet 形式盖住主区）──
  const agentToggle = page.getByLabel("收起右侧面板");
  if (await agentToggle.count()) await agentToggle.first().click();
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(400);
  const overflowByTab = {};
  for (const [tab, testId] of [["prices", "prices-tab-prices"], ["aliases", "prices-tab-aliases"], ["bindings", "prices-tab-bindings"]]) {
    await page.locator('[data-testid="' + testId + '"]').click();
    await page.waitForTimeout(300);
    overflowByTab[tab] = await page.evaluate(() => {
      const main = document.querySelector("main");
      return {
        mainOverflow: !!main && main.scrollWidth > main.clientWidth + 1,
        bodyOverflow: document.body.scrollWidth > window.innerWidth + 1,
      };
    });
  }
  for (const [tab, value] of Object.entries(overflowByTab)) {
    assert(value.mainOverflow === false && value.bodyOverflow === false, "1280 宽度 " + tab + " 页签不应横向溢出");
  }

  const bodyText = await page.evaluate(() => document.body.innerText);
  assert(!bodyText.includes(TEST_PASSWORD), "页面不应出现登录口令");
  console.log(JSON.stringify({ ok: true, checks: ["schema_api", "lookup_trace", "alias_ui", "binding_ui", "overflow1280"], port: PORT }));
} finally {
  if (browser) await browser.close().catch(() => {});
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
}
