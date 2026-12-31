// V1.2 WP5D-2：官方计价草案预填与人工确认端到端回归。
// 覆盖：新建接入方向导的官方计价草案区块（mock 模型列表；来源/抓取日期/需核对/默认不勾选）
// → 向导第一段只建接入方、第二段换密钥+线路（二次认证）→ 配置确认框关闭后才打开草案 Sheet
// → 草案 Sheet 预填（费率/规则 JSON/模式）与生效期校验 → PlanApplyDialog 二次认证（错密码拒绝、正确落库）
// → 管理库价格/规则/审计（pricing_changes）与登记库配置审计（admin_changes）分开
// → 接入方详情入口（已有条目显示“发布新版本”）→ 详情“添加线路”确认框关闭后命中草案自动打开 Sheet
// → 无写权限路径由 check-permissions 覆盖；日志/库零明文。
// 全部走真实链路：临时 uvicorn + 临时管理库 + 网关二进制迁移出的临时登记库 + 浏览器拦截模板/模型列表。
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { clearDateTime, getDateTime, inspectDateTimePicker, setDateTime } from "./date-time-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { nowAnchor, utcSeconds, DAY_MS } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.join(ROOT, ".local");
function envPick(name) {
  const file = path.join(LOCAL, "env.sh");
  if (!fs.existsSync(file)) return "";
  const text = fs.readFileSync(file, "utf8");
  const m = new RegExp("^export " + name + "=(.*)$", "m").exec(text);
  return m ? m[1].trim().replace(/^['"]|['"]$/g, "") : "";
}
const KEK = process.env.AGW_KEK || envPick("AGW_KEK");
const WORK = createTempDir("agw-pricing-drafts-");
const REGISTRY_DB = path.join(WORK, "reg.db");
const USAGE_DB = path.join(WORK, "usage.db");
const ADMIN_DB = path.join(WORK, "admin.db");
const LOG_FILE = path.join(WORK, "admin.log");
const PORT = await allocatePort();
// 相对当前时刻生成草案生效期与提案生效时间，不硬编码绝对日期。
const ANCHOR = nowAnchor();
const FUTURE_30 = utcSeconds(ANCHOR + 30 * DAY_MS);
const FUTURE_45 = utcSeconds(ANCHOR + 45 * DAY_MS);
const FUTURE_60 = utcSeconds(ANCHOR + 60 * DAY_MS);
const FUTURE_75 = utcSeconds(ANCHOR + 75 * DAY_MS);
const BASE = "http://127.0.0.1:" + PORT;
const GW_PORT = await allocatePort();
const GW_BASE = "http://127.0.0.1:" + GW_PORT;
const GATEWAY_ADMIN = "pricing-drafts-regress-" + crypto.randomBytes(8).toString("hex");
const PID = "pd-draft-" + crypto.randomBytes(3).toString("hex");
const SECRET = "sk-draft-" + crypto.randomBytes(12).toString("hex");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString().trim();
process.env.ADMIN_DB = ADMIN_DB;

const out = {};
const logFd = fs.openSync(LOG_FILE, "a");

function startServer() {
  const child = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(PORT)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: GW_BASE,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: "",
      GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
      AGW_KEK: KEK,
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

const browser = await chromium.launch({ channel: "chrome" });
let page;
try {
  fs.writeFileSync(REGISTRY_DB, "");
  const migrated = spawnSync(BIN, ["admin", "migrate", "--registry", REGISTRY_DB], { encoding: "utf8" });
  assert(migrated.status === 0, "登记库迁移失败：" + (migrated.stderr || migrated.stdout || "").slice(0, 300));
  assert(sql(REGISTRY_DB, "SELECT name FROM sqlite_master WHERE type='table' AND name='endpoints';") === "endpoints", "登记库缺 endpoints 表");
  fs.writeFileSync(USAGE_DB, "");
  const migratedUsage = spawnSync(BIN, ["admin", "migrate", "--usage", USAGE_DB], { encoding: "utf8" });
  assert(migratedUsage.status === 0, "用量库迁移失败：" + (migratedUsage.stderr || migratedUsage.stdout || "").slice(0, 300));
  assert(sql(USAGE_DB, "SELECT name FROM sqlite_master WHERE type='table' AND name='usage_daily';") === "usage_daily", "用量库缺 usage_daily 表");

  // #431 起两段向导重载失败不再自动推进下一段：临时网关用登记库副本起真实网关二进制，让第一段 provider.upsert 的重载真实成功，
  // 第二段才会切到「第 2 段」；定价类操作仍断言不需要重载。
  children.push(
    spawn(BIN, [], {
      cwd: ROOT,
      stdio: "ignore",
      env: {
        ...process.env,
        GATEWAY_LISTEN_ADDR: "127.0.0.1:" + GW_PORT,
        GATEWAY_TOKEN: "pricing-drafts-client-placeholder",
        GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
        GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
        GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
        GATEWAY_UPSTREAM_ALLOW_HTTP: "1",
        DEEPSEEK_API_KEY: "pricing-drafts-upstream-placeholder",
        NO_PROXY: "127.0.0.1,localhost",
        no_proxy: "127.0.0.1,localhost",
      },
    })
  );
  let gatewayUp = false;
  for (let i = 0; i < 80; i++) {
    if (await fetch(GW_BASE + "/healthz").then((r) => r.ok).catch(() => false)) {
      gatewayUp = true;
      break;
    }
    await sleep(250);
  }
  if (!gatewayUp) throw new Error("临时网关没有起来");
  startServer();
  await waitHealth();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  page = await context.newPage();
  const consoleErrors = [];
  page.on("console", (m) => {
    // 401 是登录前会话探测；502 是临时环境故意不接网关导致的 /api/gateway/* 不可达，均属预期
    if (m.type() === "error" && !m.text().includes("401") && !m.text().includes("502")) consoleErrors.push(m.text());
  });
  page.on("pageerror", (e) => consoleErrors.push(String(e)));

  const presetsRaw = fs.readFileSync(path.join(GW, "provider-presets.json"), "utf8");
  await page.route("**/api/presets", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: presetsRaw })
  );
  await page.route("**/api/provider-models", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ models: [{ id: "deepseek-flash", name: "" }, { id: "deepseek-v4-pro", name: "" }] }),
    })
  );

  await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
  await page.waitForFunction(() => Boolean(document.querySelector("#username") || document.querySelector("h1")), null, { timeout: 20000 });
  await loginAdmin(page, { waitMs: 1200 });
  if (await page.locator("#username").count()) {
    const { ensureTestAccount } = await import("./login-helper.mjs");
    ensureTestAccount();
    await page.locator("#username").fill("regress-admin");
    await page.locator("#password").fill(TEST_PASSWORD);
    await page.locator("button", { hasText: /^登录$/ }).click();
    await page.waitForFunction(() => !document.querySelector("#username"), null, { timeout: 20000 });
  }
  await page.goto(BASE + "/providers", { waitUntil: "networkidle" });

  // ── 1. 向导：官方计价草案预填区块 ─────────────────────────────
  await page.locator("button").filter({ hasText: "新增接入方" }).first().click();
  await page.getByText("第一步").first().waitFor({ timeout: 15000 });
  await page.locator("button").filter({ hasText: "DeepSeek" }).first().click();
  await page.locator("#nw-id").waitFor({ timeout: 20000 });
  await page.locator("#nw-id").fill(PID);
  await page.locator("#nw-name").fill("草案回归接入方");
  await page.locator("#nw-secret").fill(SECRET);
  await page.locator('[data-action="fetch-models"]').click();
  await page.waitForSelector("[data-testid=wizard-pricing-drafts]", { timeout: 20000 });
  await page.waitForFunction(() => document.querySelectorAll("[data-testid=wizard-pricing-draft]").length === 2, null, { timeout: 20000 });
  const wizardText = await page.locator("[data-testid=wizard-pricing-drafts]").innerText();
  const wizardChecked = await page.locator("[data-testid=wizard-pricing-draft] input[type=checkbox]").evaluateAll((els) => els.filter((el) => el.checked).length);
  await page.locator('[data-testid=wizard-pricing-draft][data-draft-id="deepseek-deepseek-flash"] input[type=checkbox]').check();
  out.wizard = {
    draftCount: await page.locator("[data-testid=wizard-pricing-draft]").count(),
    showsTitle: wizardText.includes("官方计价草案"),
    showsNotAuto: wizardText.includes("配置落库后确认，不会自动发布"),
    showsSource: wizardText.includes("DeepSeek 官方定价页") && wizardText.includes("抓取于 2026-12-18"),
    showsReview: wizardText.includes("需核对") && !wizardText.includes("未给出建议生效起") && !wizardText.includes("需另行填写"),
    defaultsUncheckedForReview: wizardChecked === 0,
    hasPriceAndRule: wizardText.includes("基础价") && wizardText.includes("含规则草案"),
  };

  await page.locator("button").filter({ hasText: "预览变更" }).last().click();
  const planDialog = page.locator('[role="dialog"][data-state="open"]').filter({ hasText: "先 dry-run 校验" });
  await planDialog.waitFor({ timeout: 20000 });
  await planDialog.locator("button", { hasText: "确认并应用" }).waitFor({ timeout: 20000 });
  await page.waitForTimeout(400);
  const firstPlanText = await planDialog.innerText();
  const sheetBeforeApply = await page.locator("[data-testid=official-pricing-draft-sheet]").count();
  out.wizard.firstSegment = {
    onlyProvider: firstPlanText.includes("改了什么：1 条") && firstPlanText.includes("接入方") && !firstPlanText.includes("换密钥") && !firstPlanText.includes("计价规则"),
    noPriceOps: !firstPlanText.includes("价格表") && !firstPlanText.includes("官方计价草案"),
    noSheetYet: sheetBeforeApply === 0,
  };
  await planDialog.locator("button", { hasText: "确认并应用" }).click();
  await page.getByText("第 2 段").first().waitFor({ timeout: 30000 });
  await planDialog.locator("button", { hasText: "确认并应用" }).waitFor({ timeout: 30000 });
  // #431 起切段按段会话键重挂载确认卡：先等新段计划返回并渲染三项，再读原文
  await planDialog.getByText("改了什么：").waitFor({ timeout: 30000 });
  await page.waitForTimeout(400);
  const secondPlanText = await planDialog.innerText();
  out.wizard.secondSegment = {
    reauthRequired: (await planDialog.locator("#action-confirm-password").count()) === 1,
    mentionsSecret: new RegExp("换密钥\\s+" + PID).test(secondPlanText),
    mentionsEndpoint: new RegExp("接入点\\s+" + PID + "-").test(secondPlanText),
  };
  await planDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await planDialog.locator("button", { hasText: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  await page.waitForTimeout(400);
  const sheetBeforeDialogClose = await page.locator("[data-testid=official-pricing-draft-sheet]").count();
  out.wizard.noSheetBeforeDialogClose = sheetBeforeDialogClose === 0;
  const doneButton = planDialog.locator("button").filter({ hasText: /^(完成|关闭)$/ });
  await doneButton.waitFor({ timeout: 20000 });
  await doneButton.click();
  await page.locator("[data-testid=official-pricing-draft-sheet]").waitFor({ timeout: 20000 });
  const wizardSheetCards = page.locator("[data-testid=official-pricing-draft-card]");
  out.wizard.sheetAfterApply = {
    opened: true,
    onlySelectedDraft: (await wizardSheetCards.count()) === 1 && (await page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-flash"]').count()) === 1,
    unselectedHidden: (await page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-v4-pro"]').count()) === 0,
  };

  const configState = await page.evaluate(async (pid) => {
    const [providers, endpoints] = await Promise.all([
      fetch("/api/providers").then((r) => r.json()),
      fetch("/api/endpoints").then((r) => r.json()),
    ]);
    return {
      provider: (providers.providers ?? []).some((item) => item.id === pid),
      endpointCount: (endpoints.endpoints ?? []).filter((item) => item.provider_id === pid).length,
    };
  }, PID);
  const registryOps = sql(REGISTRY_DB, "SELECT group_concat(ops_json, '|') FROM admin_changes;");
  out.config = {
    provider: configState.provider,
    endpointCount: configState.endpointCount,
    hasProviderOp: registryOps.includes("provider.upsert"),
    hasSecretOp: registryOps.includes("provider.set_secret"),
    hasEndpointOp: registryOps.includes("endpoint.upsert"),
    noPriceOpsInConfigAudit: !registryOps.includes("price.publish") && !registryOps.includes("price_rule.publish"),
    pricingNotYet: Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM model_prices;")) === 0 && Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM price_rules;")) === 0 && Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM pricing_changes;")) === 0,
  };
  // ── 3. 草案 Sheet：不同模型分页签、未建模条款放最后；单价按原币/百万 token 填写 ──
  const flashCard = page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-flash"]');
  const sheetText = await flashCard.innerText();
  const draftTabs = page.locator("[data-testid=draft-tab]");
  const unmodeledTab = page.locator("[data-testid=draft-tab-unmodeled]");
  const tabTexts = await page.locator("[data-testid=draft-tab], [data-testid=draft-tab-unmodeled]").allInnerTexts();
  await unmodeledTab.click();
  await page.locator("[data-testid=draft-unmodeled-panel]").waitFor({ timeout: 10000 });
  const unmodeledPanelText = await page.locator("[data-testid=draft-unmodeled-panel]").innerText();
  await page.locator('[data-testid=draft-tab][data-draft-id="deepseek-deepseek-flash"]').click();
  await flashCard.waitFor({ timeout: 10000 });
  const priceFrom = flashCard.locator("button[id^='draft-price-from-']").first();
  const ruleFrom = flashCard.locator("button[id^='draft-rule-from-']").first();
  const priceFromValue = await getDateTime(page, priceFrom);
  const ruleFromValue = await getDateTime(page, ruleFrom);
  const nowMs = Date.now();
  const prefilledNow = (value) => {
    const ms = Date.parse(value);
    return /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(value) && Number.isFinite(ms) && Math.abs(nowMs - ms) < 15 * 60 * 1000;
  };
  out.sheet = {
    showsNewMode: sheetText.includes("新建条目"),
    showsSource: sheetText.includes("DeepSeek 官方定价页") && sheetText.includes("抓取于 2026-12-18"),
    showsUnmodeled: (await draftTabs.count()) === 1 && (await unmodeledTab.count()) === 1 && tabTexts.length === 2 && tabTexts[1].includes("未建模条款") && /5/.test(tabTexts[1]),
    unmodeledPanelShowsTerms: unmodeledPanelText.includes("deepseek-flash") && unmodeledPanelText.includes("5 条") && unmodeledPanelText.includes("峰谷规则"),
    showsAutoNowHelp: sheetText.includes("官方按量定价未标生效日：默认按当前时刻立即生效"),
    ratesPrefilled:
      (await flashCard.locator("input[id^='draft-price-input-']").inputValue()) === "2" &&
      (await flashCard.locator("input[id^='draft-price-output-']").inputValue()) === "8" &&
      (await flashCard.locator("input[id^='draft-price-cache-read-']").inputValue()) === "0.04" &&
      (await flashCard.locator("input[id^='draft-price-cache-write-']").inputValue()) === "" &&
      (await flashCard.locator("textarea[id^='draft-rule-json-']").inputValue()).includes("off_peak_half"),
    priceUnitLabelsShowCurrency:
      sheetText.includes("输入单价（¥/1M）") &&
      sheetText.includes("输出单价（¥/1M）") &&
      sheetText.includes("缓存读取（¥/1M）"),
    priceHintExplainsConversion: sheetText.includes("¥/百万 token") && sheetText.includes("¥2/1M = 2000000") && !sheetText.includes("$0.30"),
    prefillPriceEffectiveNow: prefilledNow(priceFromValue),
    prefillRuleEffectiveNow: prefilledNow(ruleFromValue),
    noManualRfcInput: (await flashCard.locator("input[id^='draft-price-from-'], input[id^='draft-rule-from-']").count()) === 0,
  };
  out.sheet.calendar = await inspectDateTimePicker(page, priceFrom);
  const priceTo = flashCard.locator("button[id^='draft-price-to-']").first();
  out.sheet.clearableTo = {
    picked: await setDateTime(page, priceTo, FUTURE_60),
    cleared: await clearDateTime(page, priceTo),
  };
  for (const trigger of await flashCard.locator("button[id^='draft-price-from-'], button[id^='draft-rule-from-']").all()) {
    await setDateTime(page, trigger, FUTURE_30);
  }
  out.sheet.effectiveSet =
    (await getDateTime(page, priceFrom)) === FUTURE_30 &&
    (await getDateTime(page, ruleFrom)) === FUTURE_30;
  await page.locator("[data-testid=draft-preview]").click();
  const draftDialog = page.locator('[role="dialog"][data-state="open"]').filter({ hasText: "官方计价草案" });
  await draftDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  await page.locator("[data-testid=official-pricing-draft-sheet]").waitFor({ state: "hidden", timeout: 10000 }).catch(() => undefined);
  await page.waitForTimeout(150);
  const reviewText = await draftDialog.innerText();
  const confirmBtn = draftDialog.locator("button", { hasText: "确认并应用" });
  out.review = {
    title: reviewText.includes("官方计价草案（1 项）"),
    ruleImpact: reviewText.includes("不涉及（这份变更维护的是价格表或规则集）") && reviewText.includes("不需要重载"),
    showsPriceAndRule: reviewText.includes("价格表") && reviewText.includes("计价规则"),
    disabledBefore: await confirmBtn.isDisabled(),
    sheetClosed: !(await page.locator("[data-testid=official-pricing-draft-sheet]").isVisible().catch(() => false)),
  };
  await draftDialog.locator("#action-confirm-password").fill(TEST_PASSWORD + "-wrong");
  await confirmBtn.click();
  await draftDialog.getByText("密码不正确。").waitFor({ timeout: 20000 });
  out.review.wrongPasswordRejected = true;
  await draftDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await confirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const doneBtn2 = draftDialog.locator("button").filter({ hasText: /^完成$/ });
  if (await doneBtn2.count()) await doneBtn2.first().click();
  await page.waitForTimeout(500);

  const expectedPriceId = PID + "-deepseek-flash";
  const expectedRuleId = PID + "-deepseek-flash-rule";
  const afterApply = await page.evaluate(async () => {
    const [prices, rules, changes] = await Promise.all([
      fetch("/api/prices").then((r) => r.json()),
      fetch("/api/pricing/rules").then((r) => r.json()),
      fetch("/api/changes?category=price&limit=10").then((r) => r.json()),
    ]);
    return { prices: prices.prices ?? [], rules: rules.rules ?? [], changes: changes.changes ?? [] };
  });
  const priceRow = afterApply.prices.find((row) => row.provider_id === PID && row.model === "deepseek-flash" && row.native_format === "");
  const ruleRow = afterApply.rules.find((row) => row.id === expectedRuleId);
  const priceChange = afterApply.changes.find((change) => Array.isArray(change.ops) && change.ops.some((op) => op.provider_id === PID));
  out.applied = {
    priceId: priceRow?.id,
    priceVersion: priceRow?.version,
    priceInput: priceRow?.input_price_micros,
    priceOutput: priceRow?.output_price_micros,
    priceEffectiveFrom: priceRow?.effective_from,
    ruleId: ruleRow?.id,
    ruleVersion: ruleRow?.version,
    ruleBasePriceId: ruleRow?.base_price_id,
    ruleModelType: ruleRow?.pricing_model_type,
    ruleEffectiveFrom: ruleRow?.effective_from,
    ruleHasModifier: Boolean(ruleRow?.rule_json?.modifiers?.length),
    noGatewayReloadNeeded: priceChange ? priceChange.ops.every((op) => op.op === "price.publish" || op.op === "price_rule.publish") : false,
    auditFound: Boolean(priceChange && priceChange.category === "price" && priceChange.ops.some((op) => op.op === "price.publish") && priceChange.ops.some((op) => op.op === "price_rule.publish")),
    pricingAuditHasNoConfigOps: priceChange ? priceChange.ops.every((op) => !["provider.upsert", "provider.set_secret", "endpoint.upsert"].includes(op.op)) : false,
    pricingAuditCount: Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM pricing_changes;")),
    configAuditUnchanged: sql(REGISTRY_DB, "SELECT COUNT(*) FROM admin_changes WHERE ops_json LIKE '%price.publish%' OR ops_json LIKE '%price_rule.publish%';") === "0",
  };

  // ── 4. 接入方详情入口：命中模板才显示；已有条目显示发布新版本 ──
  await page.goto(BASE + "/providers/" + PID, { waitUntil: "networkidle" });
  const detailButton = page.locator("[data-testid=provider-pricing-drafts]");
  await detailButton.waitFor({ timeout: 20000 });
  await detailButton.click();
  await page.locator("[data-testid=official-pricing-draft-sheet]").waitFor({ timeout: 20000 });
  const detailFlash = page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-flash"]');
  const detailTabTexts = await page.locator("[data-testid=draft-tab], [data-testid=draft-tab-unmodeled]").allInnerTexts();
  const detailTabs = page.locator("[data-testid=draft-tab]");
  await page.locator('[data-testid=draft-tab][data-draft-id="deepseek-deepseek-flash"]').click();
  await detailFlash.waitFor({ timeout: 10000 });
  const detailFlashText = await detailFlash.innerText();
  await page.locator('[data-testid=draft-tab][data-draft-id="deepseek-deepseek-v4-pro"]').click();
  const detailPro = page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-v4-pro"]');
  await detailPro.waitFor({ timeout: 10000 });
  const detailProText = await detailPro.innerText();
  out.detail = {
    entryShown: true,
    draftCount: await detailTabs.count(),
    unmodeledTabLast: detailTabTexts.length === 3 && detailTabTexts[2].includes("未建模条款"),
    onlyActiveCardRendered: (await page.locator("[data-testid=official-pricing-draft-card]").count()) === 1,
    flashNextVersion: detailFlashText.includes("发布新版本（当前最新 v1）"),
    proNewMode: detailProText.includes("新建条目"),
  };
  await page.locator("[data-testid=official-pricing-draft-sheet]").locator("xpath=ancestor::div[@data-slot='sheet-content']").locator("button", { hasText: /^取消$/ }).click();
  await page.waitForTimeout(300);

  // ── 5. 接入点入口：详情“添加线路”确认框关闭后命中草案自动打开 Sheet ──
  const epId = PID + "-extra";
  await page.locator("button").filter({ hasText: "添加线路" }).first().click();
  await page.locator("#ep-id").waitFor({ timeout: 20000 });
  await page.locator("#ep-id").fill(epId);
  await page.locator("#ep-model").fill("deepseek-v4-pro");
  await page.locator("#ep-upstream").fill("deepseek-v4-pro");
  await page.locator("button").filter({ hasText: "预览变更" }).last().click();
  await planDialog.waitFor({ timeout: 20000 });
  await planDialog.locator("button", { hasText: "确认并应用" }).waitFor({ timeout: 20000 });
  await page.waitForTimeout(300);
  await planDialog.locator("button", { hasText: "确认并应用" }).click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  await page.waitForTimeout(400);
  const sheetBeforeEpClose = await page.locator("[data-testid=official-pricing-draft-sheet]").count();
  const doneEp = planDialog.locator("button").filter({ hasText: /^(完成|关闭)$/ });
  await doneEp.waitFor({ timeout: 20000 });
  await doneEp.click();
  await page.locator("[data-testid=official-pricing-draft-sheet]").waitFor({ timeout: 20000 });
  const epCard = page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-v4-pro"]');
  out.endpoint = {
    sheetNotBeforeClose: sheetBeforeEpClose === 0,
    sheetAutoOpened: true,
    cardShown: (await epCard.count()) === 1,
    hasPrefill: (await epCard.count()) === 1 && (await epCard.innerText()).includes("基础价草案"),
    noExtraPricing: Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM model_prices;")) === 1 && Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM price_rules;")) === 1,
  };
  await page.locator("[data-testid=official-pricing-draft-sheet]").locator("xpath=ancestor::div[@data-slot='sheet-content']").locator("button", { hasText: /^取消$/ }).click();
  await page.waitForTimeout(300);

  // ── 5b. WP5E-2：待处理跟踪提案优先作为草案来源；确认携带 proposal_id 走 WP5B 状态机 ──
  const tpId = "tp_draft_" + crypto.randomBytes(4).toString("hex");
  const tpEffective = FUTURE_45;
  const tpObserved = new Date().toISOString().slice(0, 19) + "Z";
  const tpPayload = JSON.stringify({
    summary: "DeepSeek v4-pro 输入价调整",
    proposed_fields: { model: "deepseek-v4-pro", input_price_micros: "12000000" },
    requires_review: false,
    logical_key_hint: "deepseek-v4-pro",
  }).replace(/'/g, "''");
  sql(
    ADMIN_DB,
    "INSERT INTO tracking_proposals (id, provider_id, change_type, change_level, logical_key, title, status, target_op, payload_json, effective_from, effective_to, confidence, merge_count, first_seen_at, last_seen_at, created_at, updated_at) VALUES ('" +
      tpId + "', '" + PID + "', 'price', 'warning', 'price|" + PID + "|tp-" + tpId + "', 'DeepSeek v4-pro 输入价格变化', 'pending', 'price.publish', '" +
      tpPayload + "', '" + tpEffective + "', NULL, 0.9, 1, '" + tpObserved + "', '" + tpObserved + "', '" + tpObserved + "', '" + tpObserved + "');"
  );
  sql(
    ADMIN_DB,
    "INSERT INTO tracking_proposal_evidence (proposal_id, snapshot_id, source_id, url, excerpt, observed_at, is_latest, created_at) VALUES ('" +
      tpId + "', NULL, 'price', 'https://example.test/deepseek-pricing', 'deepseek-v4-pro 输入价 $0.90 -> $1.20', '" + tpObserved + "', 1, '" + tpObserved + "');"
  );
  const proposalDraftResp = await page.evaluate(async (pid) => {
    const res = await fetch("/api/pricing/official-drafts?provider_id=" + encodeURIComponent(pid) + "&model=deepseek-v4-pro");
    return { status: res.status, body: await res.json() };
  }, PID);
  const pd = (proposalDraftResp.body.drafts ?? [])[0];
  const mismatchRes = await context.request.post(BASE + "/api/change/plan", {
    data: {
      reason: "提案错配",
      proposal_id: tpId,
      ops: [{
        op: "price.publish", id: PID + "-deepseek-v4-pro", provider_id: PID, model: "deepseek-v4-pro",
        native_format: "", currency: "CNY", input_price_micros: 12000000, output_price_micros: 27000000,
        cache_read_price_micros: 300000, effective_from: FUTURE_75,
      }],
    },
  });
  const mismatchPlan = { status: mismatchRes.status(), body: await mismatchRes.json() };
  out.proposalLink = {
    apiStatus: proposalDraftResp.status,
    apiDraftCount: (proposalDraftResp.body.drafts ?? []).length,
    apiSourceKind: pd?.source?.kind,
    apiProposalId: pd?.source?.proposal_id,
    apiEvidenceExcerpt: pd?.evidence?.[0]?.excerpt,
    apiInputOverridden: pd?.base_price?.fields?.input_price_micros,
    apiConflictReasons: pd?.review_reasons ?? [],
    apiNeedsReview: pd?.needs_review === true,
    readOnly:
      sql(ADMIN_DB, "SELECT status FROM tracking_proposals WHERE id='" + tpId + "';") === "pending" &&
      Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM model_prices;")) === 1,
    mismatchRejected:
      mismatchPlan.status === 422 &&
      mismatchPlan.body.error === "tracking_proposal_mismatch" &&
      sql(ADMIN_DB, "SELECT status FROM tracking_proposals WHERE id='" + tpId + "';") === "pending",
  };
  await page.goto(BASE + "/providers/" + PID, { waitUntil: "networkidle" });
  await page.locator("[data-testid=provider-pricing-drafts]").click();
  await page.locator("[data-testid=official-pricing-draft-sheet]").waitFor({ timeout: 20000 });
  await page.locator('[data-testid=draft-tab][data-draft-id="deepseek-deepseek-v4-pro"]').click();
  const proCard = page.locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-v4-pro"]');
  await proCard.waitFor({ timeout: 10000 });
  const proCardText = await proCard.innerText();
  out.proposalLink.ui = {
    cardCount: await page.locator("[data-testid=draft-tab]").count(),
    showsProposalBadge: proCardText.includes("上游跟踪提案"),
    showsProposalId: proCardText.includes(tpId),
    showsEvidence: proCardText.includes("deepseek-v4-pro 输入价 $0.90 -> $1.20"),
    showsConflictReason: proCardText.includes("上游提案与官方模板数值不一致"),
    inputValue: await proCard.locator("input[id^='draft-price-input-']").inputValue(),
  };
  await page.locator("[data-testid=draft-preview]").click();
  const mixedError = await page.locator("[data-testid=draft-error]").innerText();
  out.proposalLink.ui.mixedRejected = mixedError.includes("含跟踪提案的草案需单独确认");
  await page.locator('[data-testid=draft-tab][data-draft-id="deepseek-deepseek-flash"]').click();
  await page
    .locator('[data-testid=official-pricing-draft-card][data-draft-id="deepseek-deepseek-flash"] [data-testid=draft-include]')
    .uncheck();
  await page.locator("[data-testid=draft-preview]").click();
  const proposalDialog = page.locator('[role="dialog"][data-state="open"]').filter({ hasText: "官方计价草案" });
  await proposalDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const proposalConfirm = proposalDialog.locator("button", { hasText: "确认并应用" });
  await proposalDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await proposalConfirm.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const doneTp = proposalDialog.locator("button").filter({ hasText: /^完成$/ });
  if (await doneTp.count()) await doneTp.first().click();
  await page.waitForTimeout(500);
  const v4PriceRow = await page.evaluate(async (pid) => {
    const res = await fetch("/api/prices");
    const body = await res.json();
    return (body.prices ?? []).find((row) => row.provider_id === pid && row.model === "deepseek-v4-pro");
  }, PID);
  const tpAfter = sql(
    ADMIN_DB,
    "SELECT status || '|' || COALESCE(applied_change_id,'') FROM tracking_proposals WHERE id='" + tpId + "';"
  );
  out.proposalLink.applied = {
    priceInput: v4PriceRow?.input_price_micros,
    priceEffectiveFrom: v4PriceRow?.effective_from,
    proposalState: tpAfter.startsWith("applied|c_"),
    appliedChangeId: tpAfter.includes("|c_"),
    pricingChanges: Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM pricing_changes;")),
  };

  // ── 6. 零明文：管理面日志与登记库不出现测试密钥/口令 ───────────
  const logText = fs.existsSync(LOG_FILE) ? fs.readFileSync(LOG_FILE, "utf8") : "";
  const stored = sql(REGISTRY_DB, "SELECT COALESCE(credential_ciphertext,'') || '|' || COALESCE(credential_hint,'') || '|' || COALESCE(credential_fingerprint,'') FROM providers WHERE id='" + PID + "';");
  out.zeroLeak = {
    logNoSecret: !logText.includes(SECRET),
    logNoPassword: !logText.includes(TEST_PASSWORD) && !logText.includes(TEST_PASSWORD + "-wrong"),
    dbNoPlainSecret: !stored.includes(SECRET),
    storedHasSecret: stored.length > 0 && stored !== "||",
  };
  out.noConsoleErrors = consoleErrors.length === 0;
  out.consoleErrors = consoleErrors;

  out.ok =
    out.wizard.draftCount === 2 && out.wizard.showsTitle && out.wizard.showsNotAuto && out.wizard.showsSource &&
    out.wizard.showsReview && out.wizard.defaultsUncheckedForReview && out.wizard.hasPriceAndRule &&
    out.wizard.firstSegment.onlyProvider && out.wizard.firstSegment.noPriceOps && out.wizard.firstSegment.noSheetYet &&
    out.wizard.secondSegment.reauthRequired && out.wizard.secondSegment.mentionsSecret && out.wizard.secondSegment.mentionsEndpoint &&
    out.wizard.noSheetBeforeDialogClose && out.wizard.sheetAfterApply.opened && out.wizard.sheetAfterApply.onlySelectedDraft && out.wizard.sheetAfterApply.unselectedHidden &&
    out.config.provider && out.config.endpointCount > 0 && out.config.hasProviderOp && out.config.hasSecretOp && out.config.hasEndpointOp &&
    out.config.noPriceOpsInConfigAudit && out.config.pricingNotYet &&
    out.sheet.showsNewMode && out.sheet.showsSource && out.sheet.showsUnmodeled && out.sheet.unmodeledPanelShowsTerms && out.sheet.showsAutoNowHelp && out.sheet.ratesPrefilled && out.sheet.priceUnitLabelsShowCurrency && out.sheet.priceHintExplainsConversion && out.sheet.prefillPriceEffectiveNow && out.sheet.prefillRuleEffectiveNow && out.sheet.noManualRfcInput && out.sheet.calendar.dayButtons === 42 && out.sheet.calendar.hourSelect === 1 && out.sheet.calendar.minuteSelect === 1 && /^\d{4}-\d{2}$/.test(out.sheet.calendar.month) && out.sheet.calendar.hasNow && out.sheet.calendar.hasClear === false && out.sheet.clearableTo.picked === FUTURE_60 && out.sheet.clearableTo.cleared === "" && out.sheet.effectiveSet &&
    out.review.title && out.review.ruleImpact && out.review.showsPriceAndRule && out.review.disabledBefore && out.review.sheetClosed && out.review.wrongPasswordRejected &&
    out.applied.priceId === expectedPriceId && out.applied.priceVersion === 1 && out.applied.priceInput === 2000000 && out.applied.priceOutput === 8000000 &&
    out.applied.priceEffectiveFrom === FUTURE_30 && out.applied.ruleId === expectedRuleId && out.applied.ruleVersion === 1 &&
    out.applied.ruleBasePriceId === expectedPriceId && out.applied.ruleModelType === "rule_set" && out.applied.ruleEffectiveFrom === FUTURE_30 &&
    out.applied.ruleHasModifier && out.applied.noGatewayReloadNeeded && out.applied.auditFound && out.applied.pricingAuditHasNoConfigOps &&
    out.applied.pricingAuditCount === 1 && out.applied.configAuditUnchanged &&
    out.detail.entryShown && out.detail.draftCount === 2 && out.detail.unmodeledTabLast && out.detail.onlyActiveCardRendered && out.detail.flashNextVersion && out.detail.proNewMode &&
    out.endpoint.sheetNotBeforeClose && out.endpoint.sheetAutoOpened && out.endpoint.cardShown && out.endpoint.hasPrefill && out.endpoint.noExtraPricing &&
    out.proposalLink.apiStatus === 200 && out.proposalLink.apiDraftCount === 1 && out.proposalLink.apiSourceKind === "tracking_proposal" &&
    out.proposalLink.apiProposalId === tpId && out.proposalLink.apiEvidenceExcerpt === "deepseek-v4-pro 输入价 $0.90 -> $1.20" &&
    out.proposalLink.apiInputOverridden === 12000000 && out.proposalLink.apiConflictReasons.includes("tracking_proposal_differs_from_template") &&
    out.proposalLink.apiNeedsReview && out.proposalLink.readOnly && out.proposalLink.mismatchRejected &&
    out.proposalLink.ui.cardCount === 2 && out.proposalLink.ui.showsProposalBadge && out.proposalLink.ui.showsProposalId &&
    out.proposalLink.ui.showsEvidence && out.proposalLink.ui.showsConflictReason && out.proposalLink.ui.inputValue === "12" &&
    out.proposalLink.ui.mixedRejected && out.proposalLink.applied.priceInput === 12000000 &&
    out.proposalLink.applied.priceEffectiveFrom === FUTURE_45 && out.proposalLink.applied.proposalState &&
    out.proposalLink.applied.appliedChangeId && out.proposalLink.applied.pricingChanges === 2 &&
    out.zeroLeak.logNoSecret && out.zeroLeak.logNoPassword && out.zeroLeak.dbNoPlainSecret && out.zeroLeak.storedHasSecret &&
    out.noConsoleErrors;
} catch (e) {
  out.ok = false;
  out.failure = String(e).slice(0, 800);
  if (page) {
    try {
      out.debugUrl = page.url();
      out.debugText = (await page.evaluate(() => document.body.innerText)).slice(0, 800);
    } catch {}
  }
  const logText = fs.existsSync(LOG_FILE) ? fs.readFileSync(LOG_FILE, "utf8") : "";
  out.logTail = logText.slice(-1200);
} finally {
  await browser.close();
  for (const child of children) {
    try {
      child.kill("SIGTERM");
    } catch {}
  }
  try {
    fs.rmSync(WORK, { recursive: true, force: true });
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
}
console.log(JSON.stringify(out, null, 2));
process.exit(out.ok ? 0 : 1);
