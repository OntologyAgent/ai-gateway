import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { setDateTime } from "./date-time-helper.mjs";
// V1.2 WP0：模型价格表迁入管理库(ADMIN_DB) v5 与登记库 v7 移除价格表的端到端回归。
// 覆盖：旧登记库有价格数据而管理库为空时（/api/prices 503、页面提示迁移、计划拒绝、无写按钮）
// → 价格迁移 CLI（--plan 不写、迁入后行数与哈希一致、重复执行幂等、数据不一致拒绝覆盖）
// → 网关 admin migrate --registry 升 v7（--plan 不写、移除 model_prices、重复空操作）
// → 管理库价格发布 v1、v2 自动关闭上一开放版本、v3 显式生效止 → 重叠/倒挂/范围/币种/非法字段拒绝
// → 通用兜底与 CNY 原币录入 → 二次认证 → 审计分类 price（pricing_changes）与无删除入口
// → 官方计价草案接口（匹配模板、新建/升级目标、MiniMax preset_id 兜底、422 坏参数、只读零写入）
// → 价格表页面列表/版本历史/发布新版本表单/确认框密码验证 → 对话 list_prices、propose_price_publish（由 check-chat 覆盖）。
// 全部走真实链路：临时 uvicorn + 临时登记库 / 管理库 + 价格迁移 CLI + 网关二进制 migrate + Playwright。
import { chromium } from "playwright";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const WORK = fs.mkdtempSync(path.join(os.tmpdir(), "agw-prices-"));
const REGISTRY_DB = path.join(WORK, "reg.db");
const ADMIN_DB = path.join(WORK, "admin.db");
const LOG_FILE = path.join(WORK, "admin.log");
const BACKUPS = path.join(WORK, "backups");
const PORT = 9393;
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "prices-regress-" + crypto.randomBytes(8).toString("hex");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString().trim();
const tablesOf = (file) =>
  sql(file, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    .split("\n").map((s) => s.trim()).filter(Boolean);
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
      GATEWAY_BASE_URL: "http://127.0.0.1:9",
      GATEWAY_BIN: BIN,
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
function migrateCli(args) {
  const res = spawnSync(BIN, ["admin", "migrate", ...args], { encoding: "utf8" });
  let report = null;
  try { report = JSON.parse(res.stdout || "null"); } catch {}
  return { code: res.status ?? -1, report, stderr: res.stderr || "" };
}
function pricingCli(args) {
  const res = spawnSync(
    path.join(ROOT, ".venv/bin/python"),
    ["-m", "server.pricing_migration", ...args],
    { cwd: ROOT, encoding: "utf8", env: { ...process.env } }
  );
  let report = null;
  try { report = JSON.parse(res.stdout || "null"); } catch {}
  return { code: res.status ?? -1, report, stderr: res.stderr || "", stdout: res.stdout || "" };
}

const browser = await chromium.launch({ channel: "chrome" });
try {
  // 旧登记库（v6 形状）：providers / endpoints / model_prices 带一条历史价格
  sql(
    REGISTRY_DB,
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);" +
      "CREATE TABLE model_prices (id TEXT NOT NULL, version INTEGER NOT NULL, provider_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL, native_format TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT 'USD', input_price_micros INTEGER NOT NULL, output_price_micros INTEGER NOT NULL, cache_read_price_micros INTEGER NOT NULL, cache_write_price_micros INTEGER, effective_from TEXT NOT NULL, effective_to TEXT, note TEXT, created_at TEXT NOT NULL, change_id TEXT, PRIMARY KEY (id, version));" +
      "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);" +
      "INSERT INTO providers VALUES ('openrouter','OpenRouter','OPENROUTER_API_KEY',1);" +
      "INSERT INTO providers VALUES ('zhipu','智谱 GLM','ZHIPU_API_KEY',1);" +
      "INSERT INTO providers VALUES ('moonshot','Kimi','MOONSHOT_API_KEY',1);" +
      "INSERT INTO providers VALUES ('minimax','MiniMax','MINIMAX_API_KEY',1);" +
      "INSERT INTO model_prices VALUES ('legacy-ds-flash',1,'deepseek','deepseek-legacy','anthropic_messages','USD',100000,200000,10000,NULL,'2026-01-01T00:00:00Z',NULL,'旧登记库价格','2026-01-01T00:00:00Z','legacy-change-1');"
  );

  let server = startServer();
  await waitHealth();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  const getJson = (url) => page.evaluate((u) => fetch(u).then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) })), url);
  const postJson = (url, body, headers = {}) =>
    page.evaluate(
      ({ url, body, headers }) =>
        fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) }).then(async (r) => ({
          status: r.status,
          body: await r.json().catch(() => ({})),
        })),
      { url, body, headers }
    );
  const plan = async (ops, reason = "价格回归") => {
    const res = await postJson("/api/change/plan", { ops, reason });
    return { status: res.status, body: res.body, report: res.body.report ?? {}, errors: (res.body.report?.errors ?? []).join("；") || res.body.detail || res.body.error || "" };
  };
  const reauth = async (token) => {
    const res = await postJson("/api/auth/reauth", { password: TEST_PASSWORD, change_token: token });
    return String(res.body.reauth_token || "");
  };
  const apply = async (token, proof = "") => {
    const res = await postJson("/api/change/apply", { change_token: token }, proof ? { "X-Reauth-Token": proof } : {});
    return { status: res.status, body: res.body };
  };
  const applyWithReauth = async (ops, reason = "价格回归") => {
    const planned = await plan(ops, reason);
    if (!planned.body.change_token) return { planned, applied: null, proof: "" };
    let proof = "";
    if (planned.body.reauth?.required) proof = await reauth(planned.body.change_token);
    if (planned.body.reauth?.required && !proof) return { planned, applied: null, proof };
    const applied = await apply(planned.body.change_token, proof);
    return { planned, applied, proof };
  };
  const priceOp = (overrides = {}) => ({
    op: "price.publish",
    id: "ds-flash-anthropic",
    provider_id: "deepseek",
    model: "deepseek-flash",
    native_format: "anthropic_messages",
    currency: "USD",
    input_price_micros: 300000,
    output_price_micros: 1200000,
    cache_read_price_micros: 6000,
    effective_from: "2026-12-01T00:00:00+08:00",
    ...overrides,
  });

  // ── 1. 管理库为空而登记库仍有旧价格数据：迁移保护 ────────────────
  const legacyPrices = await getJson("/api/prices");
  const legacyPlan = await plan([priceOp()]);
  await page.goto(BASE + "/prices", { waitUntil: "networkidle" });
  await page.getByText("管理库还没有价格表").first().waitFor({ timeout: 20000 });
  const legacyBody = await page.evaluate(() => document.body.innerText);
  const legacyButton = await page.getByRole("button", { name: "发布价格版本" }).count();
  out.legacy = {
    status: legacyPrices.status,
    error: legacyPrices.body.error,
    detailHasMigrationHint: /server\.pricing_migration/.test(legacyPrices.body.detail ?? ""),
    planRejected: legacyPlan.report.ok === false && /server\.pricing_migration/.test(legacyPlan.errors) && /admin migrate --registry/.test(legacyPlan.errors),
    pageNotice: legacyBody.includes("管理库还没有价格表") && legacyBody.includes("python -m server.pricing_migration"),
    noWriteButton: legacyButton === 0,
  };

  // ── 2. 迁移：登记库价格表 → 管理库 v5；登记库升 v7 移除 model_prices ──
  server.kill("SIGTERM");
  await sleep(400);
  const adminCountBefore = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM model_prices;"));
  const registryBytesBefore = fs.readFileSync(REGISTRY_DB);
  const adminBytesBeforePlan = fs.readFileSync(ADMIN_DB);
  const pricePlan = pricingCli(["--registry", REGISTRY_DB, "--admin-db", ADMIN_DB, "--plan"]);
  const planUnchanged = fs.readFileSync(REGISTRY_DB).equals(registryBytesBefore) && fs.readFileSync(ADMIN_DB).equals(adminBytesBeforePlan);
  const adminCountAfterPlan = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM model_prices;"));
  const priceApply = pricingCli(["--registry", REGISTRY_DB, "--admin-db", ADMIN_DB]);
  const adminRowsAfter = sql(ADMIN_DB, "SELECT COUNT(*) || '|' || id || '|' || version || '|' || model || '|' || currency || '|' || input_price_micros || '|' || effective_from FROM model_prices ");
  const priceRerun = pricingCli(["--registry", REGISTRY_DB, "--admin-db", ADMIN_DB]);
  // 管理库被写入不一致数据时迁移必须拒绝覆盖
  sql(ADMIN_DB, "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency, input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, effective_from, effective_to, note, created_at, change_id) VALUES ('legacy-rogue', 1, '', 'rogue', '', 'USD', 1, 1, 1, NULL, '2026-01-01T00:00:00Z', NULL, '', '2026-01-01T00:00:00Z', NULL);");
  const priceMismatch = pricingCli(["--registry", REGISTRY_DB, "--admin-db", ADMIN_DB]);
  sql(ADMIN_DB, "DELETE FROM model_prices WHERE id = 'legacy-rogue';");
  out.priceMigration = {
    planCode: pricePlan.code,
    planMode: pricePlan.report?.mode,
    planTablePresent: pricePlan.report?.registry_table_present,
    planSourceCount: pricePlan.report?.source_count,
    planInserted: pricePlan.report?.inserted,
    planWouldInsert: pricePlan.report?.would_insert,
    planHashMatches: pricePlan.report?.target_hash_after === pricePlan.report?.source_hash,
    planUnchanged,
    adminCountBefore,
    adminCountAfterPlan,
    applyCode: priceApply.code,
    applyOk: priceApply.report?.ok,
    applyInserted: priceApply.report?.inserted,
    applyCount: priceApply.report?.target_count_after,
    applyCountMatches: priceApply.report?.target_count_after === priceApply.report?.source_count,
    applyHashMatches: priceApply.report?.target_hash_after === priceApply.report?.source_hash,
    applyMessageOk: /一致性校验/.test(priceApply.report?.message ?? ""),
    dbRow: adminRowsAfter,
    rerunCode: priceRerun.code,
    rerunInserted: priceRerun.report?.inserted,
    rerunIdempotent: priceRerun.report?.idempotent === true,
    rerunHashSame: priceRerun.report?.target_hash_after === priceRerun.report?.source_hash,
    mismatchCode: priceMismatch.code,
    mismatchRejected: priceMismatch.report?.ok === false && /不一致，拒绝覆盖/.test(priceMismatch.report?.error ?? ""),
  };

  const regBytesBeforePlan = fs.readFileSync(REGISTRY_DB);
  const planMigrate = migrateCli(["--registry", REGISTRY_DB, "--backup-dir", BACKUPS, "--plan"]);
  const regPlanStore = planMigrate.report?.stores?.find((s) => s.store === "registry");
  const regPlanUnchanged = fs.readFileSync(REGISTRY_DB).equals(regBytesBeforePlan);
  const actualMigrate = migrateCli(["--registry", REGISTRY_DB, "--backup-dir", BACKUPS]);
  const regActualStore = actualMigrate.report?.stores?.find((s) => s.store === "registry");
  const rerunMigrate = migrateCli(["--registry", REGISTRY_DB, "--backup-dir", BACKUPS]);
  const regRerunStore = rerunMigrate.report?.stores?.find((s) => s.store === "registry");
  const adminCountAfterRegistryMigrate = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM model_prices;"));
  out.migrate = {
    planCode: planMigrate.code,
    planPendingV7: (regPlanStore?.pending ?? []).some((step) => Number(step.version) === 7),
    planUnchanged: regPlanUnchanged,
    actualCode: actualMigrate.code,
    actualOk: actualMigrate.report?.ok === true,
    afterVersion: regActualStore?.after_version,
    appliedCount: regActualStore?.applied?.length,
    hasTable: tablesOf(REGISTRY_DB).includes("model_prices"),
    adminDataKept: adminCountAfterRegistryMigrate === 1,
    rerunNoop: rerunMigrate.code === 0 && (regRerunStore?.pending ?? []).length === 0 && (regRerunStore?.applied ?? []).length === 0,
  };

  server = startServer();
  await waitHealth();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  const afterMigratePrices = await getJson("/api/prices");
  const legacyRow = (afterMigratePrices.body.prices ?? []).find((row) => row.id === "legacy-ds-flash");
  out.migratedRead = {
    status: afterMigratePrices.status,
    count: (afterMigratePrices.body.prices ?? []).length,
    row: legacyRow
      ? {
          providerName: legacyRow.provider_name,
          model: legacyRow.model,
          currency: legacyRow.currency,
          input: legacyRow.input_price_micros,
          state: legacyRow.state,
        }
      : null,
  };

  // ── 3. v1（敏感）+ 无凭证被拒 + 正确凭证落库 ──────────────────────
  const v1Plan = await plan([priceOp()], "价格回归：v1");
  const v1NoProof = await apply(v1Plan.body.change_token);
  const v1Proof = await reauth(v1Plan.body.change_token);
  const v1Applied = await apply(v1Plan.body.change_token, v1Proof);
  out.v1 = {
    planOk: v1Plan.report.ok === true,
    reauthRequired: v1Plan.body.reauth?.required === true,
    reauthOps: v1Plan.body.reauth?.ops ?? [],
    reloadRequired: v1Plan.report.reload_required,
    impactAvailable: v1Plan.body.impact?.available === true,
    impactNoModels: (v1Plan.body.impact?.model_groups ?? []).length === 0,
    noProofStatus: v1NoProof.status,
    noProofError: v1NoProof.body.error,
    exit: v1Applied.body.exit_code,
    version: v1Applied.body.report?.changes?.[0]?.after?.version,
    changeId: v1Applied.body.change_id,
  };
  const afterV1 = await getJson("/api/prices");
  const v1Row = (afterV1.body.prices ?? []).find((row) => row.id === "ds-flash-anthropic" && row.version === 1);
  out.v1.row = v1Row
    ? {
        providerName: v1Row.provider_name,
        currency: v1Row.currency,
        effectiveFrom: v1Row.effective_from,
        state: v1Row.state,
        input: v1Row.input_price_micros,
        cacheWrite: v1Row.cache_write_price_micros,
      }
    : null;

  // ── 4. v2 自动关闭 v1；v3 显式结束时间；拒绝重叠与倒挂 ────────────
  const v2 = await applyWithReauth(
    [priceOp({ input_price_micros: 450000, output_price_micros: 1500000, cache_read_price_micros: 9000, effective_from: "2027-01-01T00:00:00+08:00", note: "调价" })],
    "价格回归：v2"
  );
  const v3 = await applyWithReauth(
    [priceOp({ input_price_micros: 500000, output_price_micros: 1600000, cache_read_price_micros: 10000, effective_from: "2027-06-01T00:00:00Z", effective_to: "2027-12-31T00:00:00Z", note: "限时价" })],
    "价格回归：v3"
  );
  const rowsAfterV3 = (await getJson("/api/prices")).body.prices ?? [];
  const rowOf = (id, version) => rowsAfterV3.find((row) => row.id === id && row.version === version);
  out.versions = {
    v2Exit: v2.applied?.body?.exit_code,
    v2Version: v2.applied?.body?.report?.changes?.[0]?.after?.version,
    v2ClosedPrevious: v2.applied?.body?.report?.changes?.[0]?.after?.closed_previous_version,
    v1ClosedAt: rowOf("ds-flash-anthropic", 1)?.effective_to,
    v1RatesKept: rowOf("ds-flash-anthropic", 1)?.input_price_micros,
    v3Exit: v3.applied?.body?.exit_code,
    v3Version: v3.applied?.body?.report?.changes?.[0]?.after?.version,
    v2ClosedAt: rowOf("ds-flash-anthropic", 2)?.effective_to,
    v3End: rowOf("ds-flash-anthropic", 3)?.effective_to,
    v1State: rowOf("ds-flash-anthropic", 1)?.state,
    v2State: rowOf("ds-flash-anthropic", 2)?.state,
    v3State: rowOf("ds-flash-anthropic", 3)?.state,
  };

  const overlap = await plan([priceOp({ effective_from: "2027-11-01T00:00:00Z" })], "价格回归：重叠");
  const backdated = await plan([priceOp({ effective_from: "2026-11-01T00:00:00Z" })], "价格回归：倒挂");
  const badEnd = await plan([priceOp({ effective_from: "2028-01-01T00:00:00Z", effective_to: "2028-01-01T00:00:00Z" })], "价格回归：坏结束");
  const scopeChange = await plan([priceOp({ currency: "CNY", effective_from: "2028-01-01T00:00:00Z" })], "价格回归：改币种");
  const dupScope = await plan([priceOp({ id: "ds-copy", effective_from: "2026-12-01T00:00:00Z" })], "价格回归：撞范围");
  const negative = await plan([priceOp({ id: "bad-price", input_price_micros: -1 })], "价格回归：负价");
  const badCurrency = await plan([priceOp({ id: "bad-currency", currency: "EUR" })], "价格回归：坏币种");
  const missingProvider = await plan([priceOp({ id: "bad-provider", provider_id: "missing" })], "价格回归：缺服务商");
  const badTime = await plan([priceOp({ id: "bad-time", effective_from: "2026-12-01 00:00:00" })], "价格回归：坏时间");
  const deleteOp = await plan([{ op: "price.delete", id: "ds-flash-anthropic" }], "价格回归：删除");
  out.rejections = {
    overlap: overlap.report.ok === false && /重叠/.test(overlap.errors),
    backdated: backdated.report.ok === false && /不能早于或等于最近版本/.test(backdated.errors),
    badEnd: badEnd.report.ok === false && /生效止必须晚于生效起/.test(badEnd.errors),
    scopeChange: scopeChange.report.ok === false && /建好后不可修改/.test(scopeChange.errors),
    dupScope: dupScope.report.ok === false && /同一适用范围已存在价格条目 ds-flash-anthropic/.test(dupScope.errors),
    negative: negative.report.ok === false && /不能为负数/.test(negative.errors),
    badCurrency: badCurrency.report.ok === false && /币种不支持/.test(badCurrency.errors),
    missingProvider: missingProvider.report.ok === false && /服务商不存在/.test(missingProvider.errors),
    badTime: badTime.report.ok === false && /生效起时间不合法/.test(badTime.errors),
    deleteRejected: deleteOp.status === 422 && deleteOp.body.error === "change_document_rejected",
  };

  // ── 5. 通用兜底 + CNY 原币录入 ────────────────────────────────────
  const cny = await applyWithReauth(
    [
      {
        op: "price.publish", id: "glm-5-3-cny", provider_id: "", model: "glm-5.3", native_format: "",
        currency: "CNY", input_price_micros: 8_000_000, output_price_micros: 28_000_000,
        cache_read_price_micros: 2_000_000, effective_from: "2026-12-01T00:00:00+08:00", note: "智谱官方人民币价",
      },
    ],
    "价格回归：通用 CNY"
  );
  const cnyRow = ((await getJson("/api/prices")).body.prices ?? []).find((row) => row.id === "glm-5-3-cny");
  out.genericCny = {
    exit: cny.applied?.body?.exit_code,
    row: cnyRow ? { provider: cnyRow.provider_id, format: cnyRow.native_format, currency: cnyRow.currency, input: cnyRow.input_price_micros } : null,
  };

  // ── 6. 审计分类 price（管理库 pricing_changes 合并进变更记录）──────
  const audit = await getJson("/api/changes?category=price&limit=100");
  const auditRows = audit.body.changes ?? [];
  const v1Audit = auditRows.find((row) => row.change_id === out.v1.changeId);
  out.audit = {
    status: audit.status,
    found: Boolean(v1Audit),
    category: v1Audit?.category,
    result: v1Audit?.result,
    source: v1Audit?.source,
    hasPriceOp: Array.isArray(v1Audit?.ops) && v1Audit.ops.some((op) => op.op === "price.publish"),
  };

  // ── 6d. 官方计价草案接口（V1.2 WP5C-2）：只读解析、MiniMax 兜底与坏参数 ──
  const draftCountsBefore = sql(ADMIN_DB, "SELECT (SELECT COUNT(*) FROM model_prices) || '|' || (SELECT COUNT(*) FROM pricing_changes);");
  const draftDeepseek = await getJson("/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash&preset_id=deepseek");
  const draftMini = await getJson("/api/pricing/official-drafts?provider_id=minimax&model=MiniMax-M4");
  const draftBad = await getJson("/api/pricing/official-drafts?provider_id=deepseek");
  const draftCountsAfter = sql(ADMIN_DB, "SELECT (SELECT COUNT(*) FROM model_prices) || '|' || (SELECT COUNT(*) FROM pricing_changes);");
  const draftDeepseekItem = (draftDeepseek.body.drafts ?? [])[0];
  const draftMiniItem = (draftMini.body.drafts ?? [])[0];
  out.drafts = {
    status: draftDeepseek.status,
    templateVersion: draftDeepseek.body.template_version,
    draftId: draftDeepseekItem?.draft_id,
    sourceKind: draftDeepseekItem?.source?.kind,
    sourceCapturedAt: draftDeepseekItem?.source?.captured_at,
    sourceUrlHttps: String(draftDeepseekItem?.source?.url ?? "").startsWith("https://"),
    priceMode: draftDeepseekItem?.base_price?.mode,
    priceId: draftDeepseekItem?.base_price?.entry_id,
    priceEffectiveFrom: draftDeepseekItem?.base_price?.fields?.effective_from,
    sampledAt: draftDeepseek.body.sampled_at,
    reviewReasonsEmpty: Array.isArray(draftDeepseekItem?.review_reasons) && draftDeepseekItem.review_reasons.length === 0,
    needsReview: draftDeepseekItem?.needs_review === true,
    hasUnmodeled: (draftDeepseekItem?.unmodeled_terms ?? []).length > 0,
    miniStatus: draftMini.status,
    miniDraftId: draftMiniItem?.draft_id,
    miniPreset: draftMiniItem?.match?.preset_id,
    miniCurrency: draftMiniItem?.match?.currency,
    badStatus: draftBad.status,
    badError: draftBad.body.error,
    badField: draftBad.body.field,
    readOnly: draftCountsBefore === draftCountsAfter,
  };

  // ── 7. 页面：列表、版本历史、发布新版本表单、确认框密码 ──────────
  await page.goto(BASE + "/prices", { waitUntil: "networkidle" });
  await page.getByText("ds-flash-anthropic").first().waitFor({ timeout: 20000 });
  const listText = await page.evaluate(() => document.body.innerText);
  const rowHandle = page.locator("tr", { hasText: "ds-flash-anthropic" }).first();
  await rowHandle.getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("限时价").first().waitFor({ timeout: 20000 });
  const historyText = await page.evaluate(() => document.body.innerText);
  await rowHandle.getByRole("button", { name: "发布新版本" }).click();
  await page.locator("#price-effective-from").waitFor({ timeout: 20000 });
  await setDateTime(page, "#price-effective-from", "2028-01-01T00:00:00+08:00");
  await page.locator("#price-input").fill("550000");
  await page.getByRole("button", { name: "预览变更" }).click();
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "发布价格版本" });
  await dialog.locator("#reauth-password").waitFor({ timeout: 20000 });
  const reviewText = await dialog.innerText();
  const confirmBtn = dialog.getByRole("button", { name: "确认并应用" });
  const disabledBefore = await confirmBtn.isDisabled();
  await dialog.locator("#reauth-password").fill(TEST_PASSWORD + "-wrong");
  await confirmBtn.click();
  await dialog.getByText("密码不正确。").waitFor({ timeout: 20000 });
  await dialog.locator("#reauth-password").fill(TEST_PASSWORD);
  await confirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const doneButton = page.getByRole("button", { name: "完成" });
  if (await doneButton.count()) await doneButton.first().click();
  await page.waitForTimeout(400);
  const afterUi = ((await getJson("/api/prices")).body.prices ?? []).filter((row) => row.id === "ds-flash-anthropic");
  const latestV4 = afterUi.sort((a, b) => b.version - a.version)[0];
  const pageButtons = await page.getByRole("button", { name: /删除/ }).count();
  const bodyAfter = await page.evaluate(() => document.body.innerText);
  const storageText = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  out.ui = {
    migratedRowVisible: listText.includes("legacy-ds-flash"),
    rowVisible: listText.includes("ds-flash-anthropic") && listText.includes("$0.3/1M"),
    cnyRowVisible: listText.includes("glm-5-3-cny") && listText.includes("¥8/1M") && listText.includes("通用") && listText.includes("不限协议"),
    historyVisible: historyText.includes("限时价") && historyText.includes("v3"),
    reviewHasPriceImpact: reviewText.includes("不涉及（这份变更维护的是价格表）") && reviewText.includes("不需要重载"),
    disabledBefore: disabledBefore === true,
    appliedVersion: latestV4?.version,
    appliedInput: latestV4?.input_price_micros,
    noDeleteButton: pageButtons === 0,
    passwordNotInPage: !bodyAfter.includes(TEST_PASSWORD) && !storageText.includes(TEST_PASSWORD),
  };
  // ── 7b. 变更记录页：计价审计行的 changes 只有 before/after 时也能渲染并展开改前改后 ──
  await page.goto(BASE + "/changes", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "变更记录" }).waitFor({ timeout: 20000 });
  await page.getByText("价格表 发布版本").first().waitFor({ timeout: 20000 });
  const changesPageText = await page.evaluate(() => document.querySelector("main")?.innerText ?? "");
  const priceAuditRow = page
    .locator("tr", { hasText: "价格表 发布版本" })
    .filter({ hasText: "改前 → 改后" })
    .first();
  const priceDiffToggle = priceAuditRow.getByRole("button", { name: "改前 → 改后" });
  const hasPriceDiffToggle = (await priceDiffToggle.count()) === 1;
  if (hasPriceDiffToggle) {
    await priceDiffToggle.click();
    await page.waitForTimeout(300);
  }
  const changesPageExpanded = await page.evaluate(() => document.querySelector("main")?.innerText ?? "");
  out.changesUi = {
    rendered: changesPageText.includes("变更记录") && changesPageText.includes("价格表 发布版本") && !changesPageText.includes("读取失败"),
    noCrash: changesPageText.includes("价格表 发布版本") && changesPageText.includes("改前 → 改后"),
    hasPriceDiffToggle,
    expandedPriceDiff:
      /输入单价/.test(changesPageExpanded) && /\/ 1M（原币）/.test(changesPageExpanded) && /→/.test(changesPageExpanded),
  };
  const adminLog = fs.readFileSync(LOG_FILE, "utf8");
  out.zeroLeak = { logNoPassword: !adminLog.includes(TEST_PASSWORD) && !adminLog.includes(TEST_PASSWORD + "-wrong") };

  await context.close();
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

const checks = {
  unreadableUntilMigrated: out.legacy?.status === 503 && out.legacy?.error === "prices_not_ready" && out.legacy?.detailHasMigrationHint === true && out.legacy?.planRejected === true && out.legacy?.pageNotice === true && out.legacy?.noWriteButton === true,
  priceMigrationPlanAndHash: out.priceMigration?.planCode === 0 && out.priceMigration?.planMode === "plan" && out.priceMigration?.planTablePresent === true && out.priceMigration?.planSourceCount === 1 && out.priceMigration?.planInserted === 0 && out.priceMigration?.planWouldInsert === 1 && out.priceMigration?.planHashMatches === true && out.priceMigration?.planUnchanged === true && out.priceMigration?.adminCountBefore === 0 && out.priceMigration?.adminCountAfterPlan === 0,
  priceMigrationAppliedAndIdempotent: out.priceMigration?.applyCode === 0 && out.priceMigration?.applyOk === true && out.priceMigration?.applyInserted === 1 && out.priceMigration?.applyCount === 1 && out.priceMigration?.applyCountMatches === true && out.priceMigration?.applyHashMatches === true && out.priceMigration?.applyMessageOk === true && out.priceMigration?.dbRow === "1|legacy-ds-flash|1|deepseek-legacy|USD|100000|2026-01-01T00:00:00Z" && out.priceMigration?.rerunCode === 0 && out.priceMigration?.rerunInserted === 0 && out.priceMigration?.rerunIdempotent === true && out.priceMigration?.rerunHashSame === true && out.priceMigration?.mismatchCode === 2 && out.priceMigration?.mismatchRejected === true,
  registryV7RemovesPriceTable: out.migrate?.planCode === 0 && out.migrate?.planPendingV7 === true && out.migrate?.planUnchanged === true && out.migrate?.actualCode === 0 && out.migrate?.actualOk === true && out.migrate?.afterVersion === 11 && out.migrate?.appliedCount === 11 && out.migrate?.hasTable === false && out.migrate?.adminDataKept === true && out.migrate?.rerunNoop === true,
  migratedRowReadable: out.migratedRead?.status === 200 && out.migratedRead?.count === 1 && out.migratedRead?.row?.providerName === "DeepSeek" && out.migratedRead?.row?.model === "deepseek-legacy" && out.migratedRead?.row?.currency === "USD" && out.migratedRead?.row?.input === 100000 && out.migratedRead?.row?.state === "active",
  v1CreateRequiresReauth: out.v1?.planOk === true && out.v1?.reauthRequired === true && JSON.stringify(out.v1?.reauthOps) === JSON.stringify(["price.publish"]) && out.v1?.reloadRequired === false && out.v1?.impactAvailable === true && out.v1?.impactNoModels === true && out.v1?.noProofStatus === 403 && out.v1?.noProofError === "reauth_required" && out.v1?.exit === 0 && out.v1?.version === 1 && out.v1?.row?.providerName === "DeepSeek" && out.v1?.row?.currency === "USD" && out.v1?.row?.effectiveFrom === "2026-11-30T16:00:00Z" && out.v1?.row?.state === "active" && out.v1?.row?.input === 300000,
  versionsCloseAndOverlap: out.versions?.v2Exit === 0 && out.versions?.v2Version === 2 && out.versions?.v2ClosedPrevious === 1 && out.versions?.v1ClosedAt === "2026-12-31T16:00:00Z" && out.versions?.v1RatesKept === 300000 && out.versions?.v3Exit === 0 && out.versions?.v3Version === 3 && out.versions?.v2ClosedAt === "2027-06-01T00:00:00Z" && out.versions?.v3End === "2027-12-31T00:00:00Z" && out.versions?.v1State === "active" && out.versions?.v2State === "scheduled" && out.versions?.v3State === "scheduled",
  validationAndNoDelete: Object.values(out.rejections ?? {}).every((value) => value === true),
  genericFallbackAndCny: out.genericCny?.exit === 0 && out.genericCny?.row?.provider === "" && out.genericCny?.row?.format === "" && out.genericCny?.row?.currency === "CNY" && out.genericCny?.row?.input === 8000000,
  auditCategoryPrice: out.audit?.status === 200 && out.audit?.found === true && out.audit?.category === "price" && out.audit?.result === "applied" && out.audit?.source === "pricing_changes" && out.audit?.hasPriceOp === true,
  officialDraftsAndMinimaxFallback: out.drafts?.status === 200 && out.drafts?.templateVersion === "2026-12-18.1" && out.drafts?.draftId === "deepseek-deepseek-flash" && out.drafts?.sourceKind === "official_template" && out.drafts?.sourceCapturedAt === "2026-12-18" && out.drafts?.sourceUrlHttps === true && out.drafts?.priceMode === "new" && out.drafts?.priceId === "deepseek-deepseek-flash" && out.drafts?.priceEffectiveFrom === out.drafts?.sampledAt && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(out.drafts?.priceEffectiveFrom ?? "") && out.drafts?.reviewReasonsEmpty === true && out.drafts?.needsReview === true && out.drafts?.hasUnmodeled === true && out.drafts?.miniStatus === 200 && out.drafts?.miniDraftId === "minimax-minimax-m4" && out.drafts?.miniPreset === "minimax" && out.drafts?.miniCurrency === "CNY" && out.drafts?.badStatus === 422 && out.drafts?.badError === "invalid_draft_query" && out.drafts?.badField === "model" && out.drafts?.readOnly === true,
  uiFlowAndReauth: out.ui?.migratedRowVisible === true && out.ui?.rowVisible === true && out.ui?.cnyRowVisible === true && out.ui?.historyVisible === true && out.ui?.reviewHasPriceImpact === true && out.ui?.disabledBefore === true && out.ui?.appliedVersion === 4 && out.ui?.appliedInput === 550000 && out.ui?.noDeleteButton === true && out.ui?.passwordNotInPage === true,
  changesPagePriceDiff: out.changesUi?.rendered === true && out.changesUi?.noCrash === true && out.changesUi?.hasPriceDiffToggle === true && out.changesUi?.expandedPriceDiff === true,
  zeroLeakAndCleanup: out.zeroLeak?.logNoPassword === true && out.cleaned === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
