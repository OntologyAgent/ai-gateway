// V1.2 WP0：模型价格表迁入管理库(ADMIN_DB) v5 与登记库 v7 移除价格表的端到端回归。
// 覆盖：旧登记库有价格数据而管理库为空时（/api/prices 503、页面提示迁移、计划拒绝、无写按钮）
// → 价格迁移 CLI（--plan 不写、迁入后行数与哈希一致、重复执行幂等、数据不一致拒绝覆盖）
// → 网关 admin migrate --registry 升 v7（--plan 不写、移除 model_prices、重复空操作）
// → 管理库价格发布 v1、v2 自动关闭上一开放版本、v3 显式生效止 → 重叠/倒挂/范围/币种/非法字段拒绝
// → 通用兜底与 CNY 原币录入 → 二次认证 → 审计分类 price（pricing_changes）与无删除入口
// → 试算接口（基础价 / 内联规则与积分 / 未计价 / 坏表达式拒绝 / 只读）
// → 规则集 price_rule.publish（二次认证、v2 自动关闭 v1、范围/倒挂/坏 CEL 拒绝、审计）
// → 规则列表 / 详情 / 版本历史接口（含 404/422 与存储规则试算）
// → 官方计价草案接口（匹配模板、新建/升级目标、MiniMax preset_id 兜底、422 坏参数、只读零写入）
// → 规则集页面 /price-rules（按编号分组、版本历史展开、详情 Sheet、发布新版本表单、二次认证应用 v3）
// → V1.2 WP2/WP3/WP4：平台费、积分包与账本、订阅套餐与持有（目录版本化、持有实例、试算、页面发布 v3 + 二次认证）
// → 价格表页面列表/版本历史/发布新版本表单/确认框密码验证 → 对话 list_prices、propose_price_publish、list_price_rules 与 propose_price_rule_publish（由 check-chat 覆盖）。
// 全部走真实链路：临时 uvicorn + 临时登记库 / 管理库 + 价格迁移 CLI + 网关二进制 migrate + Playwright。
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { setDateTime } from "./date-time-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { unreachableUrl, nowAnchor, utcSeconds, MINUTE_MS, HOUR_MS, DAY_MS } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const WORK = createTempDir("agw-prices-");
const REGISTRY_DB = path.join(WORK, "reg.db");
const ADMIN_DB = path.join(WORK, "admin.db");
const LOG_FILE = path.join(WORK, "admin.log");
const BACKUPS = path.join(WORK, "backups");
const PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "prices-regress-" + crypto.randomBytes(8).toString("hex");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString().trim();
const tablesOf = (file) =>
  sql(file, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    .split("\n").map((s) => s.trim()).filter(Boolean);
process.env.ADMIN_DB = ADMIN_DB;

// 跨年日期（COO 2027-01-01 test-plan 新规）：v1/v2/v3 生效期、拒绝用例、页面发布、持有起止、
// 账本到期与试算时点全部相对运行时刻动态生成，不用绝对日期；保证任意时刻运行
// v1=active、v2=scheduled 等状态断言都成立。
const ANCHOR = nowAnchor();
const at = (offsetMs) => utcSeconds(ANCHOR + offsetMs);
const V1_AT = at(-30 * DAY_MS);           // 各目录 v1 已生效：now-30d（运行时刻为 active）
const INSIDE_V1_AT = at(-29 * DAY_MS);    // 价格撞范围用例：落在 v1 窗口内
const BACKDATED_AT = at(-60 * DAY_MS);    // 倒挂用例：早于 v1 生效
const LEGACY_AT = at(-90 * DAY_MS);       // 迁移夹具旧价格生效时间
const LEDGER_AT_1S = at(-30 * DAY_MS + 1000); // 账本第二笔晚 1 秒（按到期顺序扣减）
const LEDGER_DEDUCT_AT = at(-29 * DAY_MS); // 扣减流水生效
const V2_AT = at(60 * MINUTE_MS);         // 各目录 v2 计划生效：now+1h（一次运行约 30s，期间仍为未来）
const V3_AT = at(2 * DAY_MS);             // 价格 v3 生效：now+2d（关闭 v2）
const V3_END = at(32 * DAY_MS);           // 价格 v3 生效止：now+32d
const OVERLAP_AT = at(3 * DAY_MS);        // 价格重叠用例：落在 v3 窗口内
const BAD_END_AT = at(33 * DAY_MS);       // 价格坏结束用例：晚于 v3 生效止
const SCOPE_AT = at(34 * DAY_MS);         // 价格改币种用例：晚于 v3 生效止
const PRICE_UI_V4 = at(35 * DAY_MS);      // 价格页面发布 v4：晚于 v3 生效止
const RULE_LATER = at(2 * DAY_MS);        // 规则拒绝用例：晚于 v2 生效
const RULE_UI_V3 = at(2 * DAY_MS);        // 规则页面发布 v3：关闭 v2
const FEE_LATER = at(2 * DAY_MS);         // 平台费拒绝用例
const FEE_UI_V3 = at(2 * DAY_MS);         // 平台费页面发布 v3：关闭 v2
const PACK_LATER = at(2 * DAY_MS);        // 积分包拒绝用例
const PACK_UI_V3 = at(2 * DAY_MS);        // 积分包页面发布 v3：关闭 v2
const PLAN_LATER = at(2 * DAY_MS);        // 套餐拒绝用例
const PLAN_UI_V3 = at(2 * DAY_MS);        // 套餐页面发布 v3：关闭 v2
const TEAM_V2_END = at(30 * DAY_MS);      // 团队套餐 v2 生效止
const PLAN_OVERLAP_AT = at(10 * DAY_MS);  // 套餐重叠用例：落在团队套餐 v2 窗口内
const HOLD_END = at(30 * DAY_MS);         // 套餐持有结束：now+30d（运行时刻仍为 active）
const HOLD_UPDATE_END = at(60 * DAY_MS);  // 持有续费后的结束时间
const LEDGER_EXPIRES_1 = at(60 * DAY_MS); // 账本第一笔到期：now+60d
const LEDGER_EXPIRES_2 = at(90 * DAY_MS); // 账本第二笔到期：now+90d
// 试算时点：锚点前一天的北京时间 16:00 / 20:00 / 23:00（23:00 落在规则峰谷窗口 22:00-06:00 内）
const CST_OFFSET_MS = 8 * HOUR_MS;
const cstPastAt = (daysAgo, hour) => {
  const dayStart = Math.floor((ANCHOR - daysAgo * DAY_MS + CST_OFFSET_MS) / DAY_MS) * DAY_MS - CST_OFFSET_MS;
  return utcSeconds(dayStart + hour * HOUR_MS);
};
const SIM_TS = cstPastAt(1, 16);
const SIM_TS_EVENT = cstPastAt(1, 20);
const SIM_TS_RULE = cstPastAt(1, 23);
const SIM_PERIOD_KEY = SIM_TS_EVENT.slice(0, 7); // 平台费月键按 UTC 时间戳月份（与 fee_period_key 一致）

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
      GATEWAY_BASE_URL: unreachableUrl(),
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
      "INSERT INTO model_prices VALUES ('legacy-ds-flash',1,'deepseek','deepseek-legacy','anthropic_messages','USD',100000,200000,10000,NULL,'" + LEGACY_AT + "',NULL,'旧登记库价格','" + LEGACY_AT + "','legacy-change-1');"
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
  // #237 起非法表单值会在计划前被服务端字段校验以 422 form_validation_failed 拒绝；
  // 既有业务层拒绝仍以 report.ok=false 返回，两种拒绝形状都算通过。
  const rejected = (res, needle) =>
    (res.status === 422 && res.body?.error === "form_validation_failed" && res.errors.length > 0) ||
    (res.report.ok === false && needle.test(res.errors));
  const rejectedPlain = (res) =>
    (res.status === 422 && res.body?.error === "form_validation_failed" && res.errors.length > 0) ||
    res.report.ok === false;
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
    effective_from: V1_AT,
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
  sql(ADMIN_DB, "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency, input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, effective_from, effective_to, note, created_at, change_id) VALUES ('legacy-rogue', 1, '', 'rogue', '', 'USD', 1, 1, 1, NULL, '" + LEGACY_AT + "', NULL, '', '" + LEGACY_AT + "', NULL);");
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
    [priceOp({ input_price_micros: 450000, output_price_micros: 1500000, cache_read_price_micros: 9000, effective_from: V2_AT, note: "调价" })],
    "价格回归：v2"
  );
  const v3 = await applyWithReauth(
    [priceOp({ input_price_micros: 500000, output_price_micros: 1600000, cache_read_price_micros: 10000, effective_from: V3_AT, effective_to: V3_END, note: "限时价" })],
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

  const overlap = await plan([priceOp({ effective_from: OVERLAP_AT })], "价格回归：重叠");
  const backdated = await plan([priceOp({ effective_from: BACKDATED_AT })], "价格回归：倒挂");
  const badEnd = await plan([priceOp({ effective_from: BAD_END_AT, effective_to: BAD_END_AT })], "价格回归：坏结束");
  const scopeChange = await plan([priceOp({ currency: "CNY", effective_from: SCOPE_AT })], "价格回归：改币种");
  const dupScope = await plan([priceOp({ id: "ds-copy", effective_from: INSIDE_V1_AT })], "价格回归：撞范围");
  const negative = await plan([priceOp({ id: "bad-price", input_price_micros: -1 })], "价格回归：负价");
  const badCurrency = await plan([priceOp({ id: "bad-currency", currency: "EUR" })], "价格回归：坏币种");
  const missingProvider = await plan([priceOp({ id: "bad-provider", provider_id: "missing" })], "价格回归：缺服务商");
  const badTime = await plan([priceOp({ id: "bad-time", effective_from: V1_AT.slice(0, 10) + " 00:00:00" })], "价格回归：坏时间");
  const deleteOp = await plan([{ op: "price.delete", id: "ds-flash-anthropic" }], "价格回归：删除");
  out.rejections = {
    overlap: overlap.report.ok === false && /重叠/.test(overlap.errors),
    backdated: backdated.report.ok === false && /不能早于或等于最近版本/.test(backdated.errors),
    badEnd: rejected(badEnd, /生效止必须晚于生效起/),
    scopeChange: scopeChange.report.ok === false && /建好后不可修改/.test(scopeChange.errors),
    dupScope: dupScope.report.ok === false && /同一适用范围已存在价格条目 ds-flash-anthropic/.test(dupScope.errors),
    negative: rejected(negative, /不能为负数/),
    badCurrency: rejected(badCurrency, /币种不支持/),
    missingProvider: missingProvider.report.ok === false && /服务商不存在/.test(missingProvider.errors),
    badTime: rejected(badTime, /生效起时间不合法/),
    deleteRejected: deleteOp.status === 422 && deleteOp.body.error === "change_document_rejected",
  };

  // ── 5. 通用兜底 + CNY 原币录入 ────────────────────────────────────
  const cny = await applyWithReauth(
    [
      {
        op: "price.publish", id: "glm-5-3-cny", provider_id: "", model: "glm-5.3", native_format: "",
        currency: "CNY", input_price_micros: 8_000_000, output_price_micros: 28_000_000,
        cache_read_price_micros: 2_000_000, effective_from: V1_AT, note: "智谱官方人民币价",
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

  // ── 6b. 试算接口：只读、返回逐项费用 / 积分 / 标签 / 解释，缺失价格未计价，坏表达式失败关闭 ──
  const pricesBeforeSim = ((await getJson("/api/prices")).body.prices ?? []).length;
  const changesBeforeSim = ((await getJson("/api/changes?category=price&limit=100")).body.changes ?? []).length;
  const simBase = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "deepseek-flash", native_format: "anthropic_messages",
    ts: SIM_TS, usage: { input_tokens: 1000, output_tokens: 500 },
  });
  const simRule = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "deepseek-flash", native_format: "anthropic_messages",
    ts: SIM_TS, usage: { input_tokens: 1000 },
    rule: {
      pricing_model_type: "rule_set",
      rule_json: {
        include_base_price: true,
        modifiers: [{ id: "half", effect: "multiply", params: { numerator: 1, denominator: 2 } }],
        credits: [{ id: "pts", primitive: "fixed", params: { credits: 5 } }],
      },
    },
  });
  const simUnpriced = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "no-such-model", native_format: "anthropic_messages",
    ts: SIM_TS, usage: { input_tokens: 10 },
  });
  const simBad = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "deepseek-flash", native_format: "anthropic_messages",
    usage: { input_tokens: 10 },
    rule: {
      pricing_model_type: "rule_set",
      rule_json: { include_base_price: true, credits: [{ id: "bad", primitive: "cel_expression", params: { expression: "1 +" } }] },
    },
  });
  const pricesAfterSim = ((await getJson("/api/prices")).body.prices ?? []).length;
  const changesAfterSim = ((await getJson("/api/changes?category=price&limit=100")).body.changes ?? []).length;
  out.simulate = {
    baseStatus: simBase.status, baseOk: simBase.body.ok, baseState: simBase.body.status,
    baseTotal: simBase.body.total_micros, basePriceId: simBase.body.base_price?.id,
    basePriceVersion: simBase.body.base_price?.version,
    baseLines: (simBase.body.lines ?? []).map((line) => [line.meter, line.amount_micros]),
    baseHasTrace: Array.isArray(simBase.body.trace) && simBase.body.trace.length > 0 && (simBase.body.price_tags ?? []).length > 0,
    ruleStatus: simRule.status, ruleState: simRule.body.status, ruleTotal: simRule.body.total_micros,
    ruleCredits: simRule.body.total_credits, ruleCreditId: simRule.body.credits?.[0]?.id,
    ruleTags: simRule.body.price_tags ?? [],
    unpricedStatus: simUnpriced.status, unpricedState: simUnpriced.body.status,
    unpricedTotal: simUnpriced.body.total_micros, unpricedReasons: simUnpriced.body.unpriced_reasons ?? [],
    badStatus: simBad.status, badError: simBad.body.error,
    readOnly: pricesBeforeSim === pricesAfterSim && changesBeforeSim === changesAfterSim,
  };

  // ── 6c. 规则集 price_rule.publish 与列表 / 详情 / 版本历史 ───────
  const ruleOp = (overrides = {}) => ({
    op: "price_rule.publish",
    id: "ds-pricing-rule",
    provider_id: "deepseek",
    model: "deepseek-flash",
    native_format: "anthropic_messages",
    currency: "USD",
    effective_from: V1_AT,
    base_price_id: "ds-flash-anthropic",
    pricing_model_type: "rule_set",
    rule_json: {
      include_base_price: true,
      modifiers: [{
        id: "rule_offpeak", effect: "multiply", params: { numerator: 1, denominator: 2 },
        when: { time_window: { timezone: "Asia/Shanghai", start: "22:00", end: "06:00" } },
      }],
      credits: [{ id: "rule_points", primitive: "price_equivalent", params: { micros_per_credit: 100 } }],
    },
    note: "规则回归 v1",
    ...overrides,
  });
  const r1Plan = await plan([ruleOp()], "价格回归：规则 v1");
  const r1Applied = await applyWithReauth([ruleOp()], "价格回归：规则 v1");
  const r2Applied = await applyWithReauth(
    [ruleOp({
      effective_from: V2_AT,
      rule_json: {
        include_base_price: true,
        modifiers: [{ id: "rule_promo", effect: "multiply", params: { factor: "0.75" } }],
      },
      note: "规则回归 v2",
    })],
    "价格回归：规则 v2"
  );
  const rulesList = await getJson("/api/pricing/rules");
  const ruleRows = rulesList.body.rules ?? [];
  const ruleV1 = ruleRows.find((row) => row.id === "ds-pricing-rule" && row.version === 1);
  const ruleV2 = ruleRows.find((row) => row.id === "ds-pricing-rule" && row.version === 2);
  const ruleDetail = await getJson("/api/pricing/rules/ds-pricing-rule");
  const ruleDetailV2 = await getJson("/api/pricing/rules/ds-pricing-rule?version=2");
  const ruleHistory = await getJson("/api/pricing/rules/ds-pricing-rule/versions");
  const ruleMissing = await getJson("/api/pricing/rules/no-such-rule");
  const ruleMissingVersions = await getJson("/api/pricing/rules/no-such-rule/versions");
  const ruleBadVersion = await getJson("/api/pricing/rules/ds-pricing-rule?version=0");
  const ruleBadLimit = await getJson("/api/pricing/rules?limit=0");
  const ruleBackdated = await plan([ruleOp({ effective_from: BACKDATED_AT })], "价格回归：规则倒挂");
  const ruleScopeChange = await plan([ruleOp({ effective_from: RULE_LATER, model: "other-model" })], "价格回归：规则改范围");
  const ruleBadCel = await plan([ruleOp({
    effective_from: RULE_LATER,
    rule_json: { include_base_price: true, credits: [{ id: "bad", primitive: "cel_expression", params: { expression: "1 +" } }] },
  })], "价格回归：规则坏 CEL");
  const ruleBadType = await plan([ruleOp({ effective_from: RULE_LATER, pricing_model_type: "no_such_type" })], "价格回归：规则坏类型");
  const ruleExtraField = await plan([ruleOp({ effective_from: RULE_LATER, extra: 1 })], "价格回归：规则多余字段");
  const ruleSim = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "deepseek-flash", native_format: "anthropic_messages",
    ts: SIM_TS_RULE, usage: { input_tokens: 1000 }, rule_id: "ds-pricing-rule",
  });
  const ruleAudit = await getJson("/api/changes?category=price&limit=100");
  const ruleAuditRow = (ruleAudit.body.changes ?? []).find(
    (row) => Array.isArray(row.ops) && row.ops.some((op) => op.op === "price_rule.publish")
  );
  out.rules = {
    planOk: r1Plan.report.ok === true,
    planReauthRequired: r1Plan.body.reauth?.required === true,
    planReauthOps: r1Plan.body.reauth?.ops ?? [],
    v1Exit: r1Applied.applied?.body?.exit_code,
    v1Version: r1Applied.applied?.body?.report?.changes?.[0]?.after?.version,
    v1EffectiveFrom: r1Applied.applied?.body?.report?.changes?.[0]?.after?.effective_from,
    v2Exit: r2Applied.applied?.body?.exit_code,
    v2Version: r2Applied.applied?.body?.report?.changes?.[0]?.after?.version,
    v2ClosedPrevious: r2Applied.applied?.body?.report?.changes?.[0]?.after?.closed_previous_version,
    listStatus: rulesList.status,
    v1Row: ruleV1 ? { state: ruleV1.state, effectiveTo: ruleV1.effective_to, providerName: ruleV1.provider_name, modelType: ruleV1.pricing_model_type, baseId: ruleV1.base_price_id, hasRuleJson: Boolean(ruleV1.rule_json && ruleV1.rule_json.include_base_price) } : null,
    v2Row: ruleV2 ? { state: ruleV2.state, effectiveFrom: ruleV2.effective_from } : null,
    detailStatus: ruleDetail.status,
    detailVersion: ruleDetail.body.rule?.version,
    detailState: ruleDetail.body.rule?.state,
    detailV2Version: ruleDetailV2.body.rule?.version,
    detailV2State: ruleDetailV2.body.rule?.state,
    historyStatus: ruleHistory.status,
    historyVersions: (ruleHistory.body.versions ?? []).map((row) => [row.version, row.state]),
    missingStatus: ruleMissing.status,
    missingError: ruleMissing.body.error,
    missingVersionsStatus: ruleMissingVersions.status,
    missingVersionsError: ruleMissingVersions.body.error,
    badVersionStatus: ruleBadVersion.status,
    badVersionError: ruleBadVersion.body.error,
    badLimitStatus: ruleBadLimit.status,
    badLimitError: ruleBadLimit.body.error,
    backdatedRejected: ruleBackdated.report.ok === false && /不能早于或等于最近版本/.test(ruleBackdated.errors),
    scopeRejected: ruleScopeChange.report.ok === false && /建好后不可修改/.test(ruleScopeChange.errors),
    badCelRejected: rejected(ruleBadCel, /编译失败/),
    badTypeRejected: rejected(ruleBadType, /未知定价模型类型/),
    extraFieldRejected: ruleExtraField.status === 422 && ruleExtraField.body.error === "change_document_rejected",
    simStatus: ruleSim.status,
    simState: ruleSim.body.status,
    simTotal: ruleSim.body.total_micros,
    simCredits: ruleSim.body.total_credits,
    simRuleSource: ruleSim.body.rule_source,
    simRuleId: ruleSim.body.rule?.id,
    simRuleVersion: ruleSim.body.rule?.version,
    simBaseId: ruleSim.body.base_price?.id,
    simBaseVersion: ruleSim.body.base_price?.version,
    simTags: ruleSim.body.price_tags ?? [],
    auditFoundRuleOp: Boolean(ruleAuditRow && ruleAuditRow.category === "price" && ruleAuditRow.ops.some((op) => op.op === "price_rule.publish")),
  };

  // ── 6e. 平台费与 BYOK 费 provider_fee.publish（V1.2 WP2）──────────────────
  const feeOp = (overrides = {}) => ({
    op: "provider_fee.publish",
    id: "or-card-fee",
    provider_id: "openrouter",
    name: "OpenRouter 标准卡平台费",
    fee_type: "platform_fee",
    basis: "topup_amount",
    currency: "USD",
    charge_to: "on_top",
    stack_group: "openrouter-topup",
    condition_json: { payment_method: "card" },
    effect_json: { percentage: "5.5", minimum_micros: 800000, period: "one_time" },
    effective_from: V1_AT,
    note: "平台费回归",
    ...overrides,
  });
  const feePlan = await plan([feeOp()], "价格回归：平台费");
  const feeApplied = await applyWithReauth([
    feeOp(),
    feeOp({
      id: "or-crypto-fee", name: "OpenRouter 加密充值平台费",
      condition_json: { payment_method: "crypto" }, effect_json: { percentage: "5" },
    }),
    feeOp({
      id: "or-business-fee", name: "OpenRouter 商业账户平台费",
      condition_json: { account_tier: "business" }, effect_json: { percentage: "8" },
    }),
    feeOp({
      id: "or-byok-fee", name: "OpenRouter BYOK 费", fee_type: "byok_fee", basis: "byok_cost",
      charge_to: "credit_balance", stack_group: "", condition_json: { byok: true },
      effect_json: { percentage: "5", waiver_micros: 25000000000, period: "month" },
    }),
  ], "价格回归：平台费发布");
  const feesList = await getJson("/api/pricing/fees");
  const feeRows = feesList.body.fees ?? [];
  const cardRow = feeRows.find((row) => row.id === "or-card-fee" && row.version === 1);
  const byokRow = feeRows.find((row) => row.id === "or-byok-fee" && row.version === 1);
  const feeDetail = await getJson("/api/pricing/fees/or-card-fee");
  const feeHistory = await getJson("/api/pricing/fees/or-card-fee/versions");
  const feeMissing = await getJson("/api/pricing/fees/no-such-fee");
  const feeMissingVersions = await getJson("/api/pricing/fees/no-such-fee/versions");
  const feeBadVersion = await getJson("/api/pricing/fees/or-card-fee?version=0");
  const feeBadLimit = await getJson("/api/pricing/fees?limit=0");
  const feeByokFilter = await getJson("/api/pricing/fees?fee_type=byok_fee");
  const feeBackdated = await plan([feeOp({ effective_from: V1_AT })], "价格回归：平台费倒挂");
  const feeScopeChange = await plan([feeOp({ effective_from: FEE_LATER, basis: "monthly_subtotal" })], "价格回归：平台费改基数");
  const feeBadEffect = await plan([feeOp({ effective_from: FEE_LATER, effect_json: { percentage: "120" } })], "价格回归：平台费坏费率");
  const feeBadCondition = await plan([feeOp({ effective_from: FEE_LATER, condition_json: { payment_method: "bogus" } })], "价格回归：平台费坏条件");
  const feeExtraField = await plan([feeOp({ effective_from: FEE_LATER, extra: 1 })], "价格回归：平台费多余字段");
  const feeV2 = await applyWithReauth([feeOp({
    effective_from: V2_AT,
    effect_json: { percentage: "6", period: "one_time" },
    note: "平台费调价",
  })], "价格回归：平台费 v2");
  const feeAudit = await getJson("/api/changes?category=price&limit=100");
  const feeAuditRow = (feeAudit.body.changes ?? []).find(
    (row) => Array.isArray(row.ops) && row.ops.some((op) => op.op === "provider_fee.publish")
  );
  const changesBeforeFeeSim = ((await getJson("/api/changes?category=price&limit=100")).body.changes ?? []).length;
  const feeSimLow = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-card-fee", fee_basis_micros: 10000000, context: { payment_method: "card" },
  });
  const feeSimHigh = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-card-fee", fee_basis_micros: 100000000, context: { payment_method: "card" },
  });
  const feeSimCrypto = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-crypto-fee", fee_basis_micros: 100000000, context: { payment_method: "crypto" },
  });
  const feeSimBusiness = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-business-fee", fee_basis_micros: 100000000, context: { account_tier: "business" },
  });
  const feeSimMiss = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-crypto-fee", fee_basis_micros: 100000000, context: { payment_method: "card" },
  });
  const feeSimByok = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-byok-fee", fee_basis_micros: 30000000000, context: { byok: true },
  });
  const feeSimNoBasis = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 }, fee_id: "or-card-fee",
  });
  const feeSimUnknown = await postJson("/api/pricing/simulate", {
    provider_id: "openrouter", model: "openrouter-model", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "no-such-fee", fee_basis_micros: 100000000,
  });
  const feeSimWrongScope = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "deepseek-flash", native_format: "anthropic_messages",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    fee_id: "or-card-fee", fee_basis_micros: 100000000,
  });
  const changesAfterFeeSim = ((await getJson("/api/changes?category=price&limit=100")).body.changes ?? []).length;
  out.fees = {
    planOk: feePlan.report.ok === true,
    planReauthRequired: feePlan.body.reauth?.required === true,
    planReauthOps: feePlan.body.reauth?.ops ?? [],
    planImpactAvailable: feePlan.body.impact?.available === true,
    planNoModels: (feePlan.body.impact?.model_groups ?? []).length === 0,
    planReloadRequired: feePlan.report.reload_required,
    appliedExit: feeApplied.applied?.body?.exit_code,
    appliedCount: feeApplied.applied?.body?.report?.changes?.length,
    listStatus: feesList.status,
    rowsCount: feeRows.length,
    cardRow: cardRow
      ? {
          state: cardRow.state, providerName: cardRow.provider_name, chargeTo: cardRow.charge_to,
          stackGroup: cardRow.stack_group, effectPercentage: cardRow.effect_json?.percentage,
          conditionMethod: cardRow.condition_json?.payment_method,
        }
      : null,
    byokRow: byokRow
      ? {
          feeType: byokRow.fee_type, basis: byokRow.basis, chargeTo: byokRow.charge_to,
          waiver: byokRow.effect_json?.waiver_micros, period: byokRow.effect_json?.period,
        }
      : null,
    detailStatus: feeDetail.status,
    detailVersion: feeDetail.body.fee?.version,
    detailState: feeDetail.body.fee?.state,
    historyStatus: feeHistory.status,
    historyVersions: (feeHistory.body.versions ?? []).map((row) => [row.version, row.state]),
    missingStatus: feeMissing.status,
    missingError: feeMissing.body.error,
    missingVersionsStatus: feeMissingVersions.status,
    missingVersionsError: feeMissingVersions.body.error,
    badVersionStatus: feeBadVersion.status,
    badVersionError: feeBadVersion.body.error,
    badLimitStatus: feeBadLimit.status,
    badLimitError: feeBadLimit.body.error,
    byokFilterCount: (feeByokFilter.body.fees ?? []).length,
    backdatedRejected: feeBackdated.report.ok === false,
    scopeRejected: feeScopeChange.report.ok === false,
    badEffectRejected: rejectedPlain(feeBadEffect),
    badConditionRejected: rejectedPlain(feeBadCondition),
    extraFieldRejected: feeExtraField.status === 422,
    v2Exit: feeV2.applied?.body?.exit_code,
    v2Version: feeV2.applied?.body?.report?.changes?.[0]?.after?.version,
    v2ClosedPrevious: feeV2.applied?.body?.report?.changes?.[0]?.after?.closed_previous_version,
    auditFoundFeeOp: Boolean(feeAuditRow && feeAuditRow.category === "price" && feeAuditRow.ops.some((op) => op.op === "provider_fee.publish")),
    simLowStatus: feeSimLow.status,
    simLowFee: feeSimLow.body.fee?.fee_micros,
    simLowMatched: feeSimLow.body.fee?.matched,
    simLowSteps: (feeSimLow.body.fee?.explanation ?? []).map((step) => step.step),
    simLowChargeTo: feeSimLow.body.fee?.charge_to,
    simHighFee: feeSimHigh.body.fee?.fee_micros,
    simCryptoFee: feeSimCrypto.body.fee?.fee_micros,
    simBusinessFee: feeSimBusiness.body.fee?.fee_micros,
    simMissMatched: feeSimMiss.body.fee?.matched,
    simMissFee: feeSimMiss.body.fee?.fee_micros,
    simMissResultMet: feeSimMiss.body.fee?.condition_results?.[0]?.met,
    simByokFee: feeSimByok.body.fee?.fee_micros,
    simByokWaiver: feeSimByok.body.fee?.waiver_applied_micros,
    simByokEffectiveBasis: feeSimByok.body.fee?.effective_basis_micros,
    simByokChargeTo: feeSimByok.body.fee?.charge_to,
    simByokPeriod: feeSimByok.body.fee?.period,
    simByokPeriodKey: feeSimByok.body.fee?.period_key,
    simNoBasisStatus: feeSimNoBasis.status,
    simNoBasisError: feeSimNoBasis.body.error,
    simUnknownStatus: feeSimUnknown.status,
    simUnknownError: feeSimUnknown.body.error,
    simWrongScopeStatus: feeSimWrongScope.status,
    simWrongScopeError: feeSimWrongScope.body.error,
    simReadOnly: changesBeforeFeeSim === changesAfterFeeSim,
  };

  // ── 6f. 积分包与积分账本（V1.2 WP3）：目录发布 / 版本化、账本只追加、余额重算、试算扣减与豁免 ──
  const packOp = (overrides = {}) => ({
    op: "credit_pack.publish",
    id: "glm-booster-10000",
    provider_id: "zhipu",
    kind: "pack",
    name: "GLM 加油包 10,000 积分",
    currency: "CNY",
    price_json: {},
    credits_json: { mode: "fixed", credits: 10000 },
    validity_json: { months: 2 },
    limits_json: { max_purchases_per_month: 3 },
    eligibility_json: { usable_only_with_active_plan: true },
    application_json: { exempt_overage: true },
    refund_json: { refundable: true, unused_only: true, before_expiry_only: true },
    effective_from: V1_AT,
    note: "积分包回归",
    ...overrides,
  });
  const packPlan = await plan([packOp()], "价格回归：积分包");
  const packApplied = await applyWithReauth([
    packOp(),
    packOp({ id: "glm-booster-30000", name: "GLM 加油包 30,000 积分", credits_json: { mode: "fixed", credits: 30000 } }),
    packOp({
      id: "kimi-extra-usage", provider_id: "moonshot", kind: "extra_usage", name: "Kimi Extra Usage",
      currency: "USD", credits_json: { mode: "api_price" }, validity_json: { never_expires: true },
      limits_json: { min_amount_micros: 10000000, daily_amount_limit_micros: 1000000000, balance_cap_micros: 2000000000, max_purchases_per_day: 10 },
      eligibility_json: { requires_active_plan: true }, application_json: { auto_deduct: true },
      refund_json: { refundable: false },
    }),
    packOp({
      id: "minimax-credits", provider_id: "minimax", name: "MiniMax Credits",
      credits_json: { mode: "api_price" }, validity_json: { months: 12 },
      limits_json: {}, eligibility_json: {}, application_json: { priority: 10 }, refund_json: { refundable: false },
    }),
  ], "价格回归：积分包发布");
  const packsList = await getJson("/api/pricing/credit-packs");
  const packRows = packsList.body.packs ?? [];
  const glmPackRow = packRows.find((row) => row.id === "glm-booster-10000" && row.version === 1);
  const kimiPackRow = packRows.find((row) => row.id === "kimi-extra-usage");
  const packDetail = await getJson("/api/pricing/credit-packs/glm-booster-10000");
  const packHistory = await getJson("/api/pricing/credit-packs/glm-booster-10000/versions");
  const packMissing = await getJson("/api/pricing/credit-packs/no-such-pack");
  const packMissingVersions = await getJson("/api/pricing/credit-packs/no-such-pack/versions");
  const packBadVersion = await getJson("/api/pricing/credit-packs/glm-booster-10000?version=0");
  const packBadLimit = await getJson("/api/pricing/credit-packs?limit=0");
  const packKindFilter = await getJson("/api/pricing/credit-packs?kind=extra_usage");
  const packBackdated = await plan([packOp({ effective_from: V1_AT })], "价格回归：积分包倒挂");
  const packScopeChange = await plan([packOp({ effective_from: PACK_LATER, kind: "balance_topup", credits_json: { mode: "api_price" } })], "价格回归：积分包改类型");
  const packBadCredits = await plan([packOp({ id: "bad-pack", credits_json: { mode: "fixed" } })], "价格回归：积分包坏面额");
  const packBadValidity = await plan([packOp({ id: "bad-pack", validity_json: {} })], "价格回归：积分包坏有效期");
  const packExtraField = await plan([packOp({ id: "bad-pack", extra: 1 })], "价格回归：积分包多余字段");
  const packV2 = await applyWithReauth([
    packOp({ effective_from: V2_AT, credits_json: { mode: "fixed", credits: 12000 }, note: "调整面额" }),
  ], "价格回归：积分包 v2");

  const ledgerOp = (overrides = {}) => ({
    op: "credit_ledger.append",
    provider_id: "zhipu",
    wallet_id: "w-glm",
    entry_type: "topup",
    source_kind: "pack",
    source_id: "glm-booster-10000",
    source_version: 1,
    credits: 10000,
    amount_micros: 10000000,
    currency: "CNY",
    scope_json: { model: "glm-5" },
    effective_from: V1_AT,
    expires_at: LEDGER_EXPIRES_1,
    priority: 0,
    cost_basis: "cash",
    ...overrides,
  });
  const ledgerPlan = await plan([ledgerOp()], "价格回归：账本追加");
  const ledgerApplied = await applyWithReauth([
    ledgerOp(),
    ledgerOp({
      source_id: "glm-booster-30000", source_version: 1, credits: 30000, scope_json: {},
      expires_at: LEDGER_EXPIRES_2, effective_from: LEDGER_AT_1S,
    }),
    ledgerOp({
      entry_type: "deduct", source_kind: "usage", source_id: "req-1", credits: -500, scope_json: {},
      expires_at: null, effective_from: LEDGER_DEDUCT_AT, note: "调用扣减",
    }),
  ], "价格回归：账本写入");
  const ledgerRead = await getJson("/api/pricing/ledger");
  const ledgerFilterPay = await getJson("/api/pricing/ledger?entry_type=deduct");
  const creditAudit = await getJson("/api/changes?category=price&limit=100");
  const packAuditRow = (creditAudit.body.changes ?? []).find(
    (row) => Array.isArray(row.ops) && row.ops.some((op) => op.op === "credit_pack.publish")
  );
  const ledgerAuditRow = (creditAudit.body.changes ?? []).find(
    (row) => Array.isArray(row.ops) && row.ops.some((op) => op.op === "credit_ledger.append")
  );
  const ledgerCountBeforeSim = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM provider_credit_ledger;"));
  const creditSim = await postJson("/api/pricing/simulate", {
    provider_id: "zhipu", model: "glm-5", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    credits_needed: 50000, wallet_id: "w-glm",
  });
  const creditSimError = await postJson("/api/pricing/simulate", {
    provider_id: "", model: "glm-5", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 }, credits_needed: 10,
  });
  const ledgerCountAfterSim = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM provider_credit_ledger;"));
  const ledgerEntries = ledgerRead.body.entries ?? [];
  const ledgerBalances = ledgerRead.body.balances ?? [];
  const glmBalance = ledgerBalances.find((item) => item.provider_id === "zhipu" && item.wallet_id === "w-glm");
  out.creditPacks = {
    packPlanOk: packPlan.report.ok === true,
    packPlanReauthRequired: packPlan.body.reauth?.required === true,
    packPlanReauthOps: packPlan.body.reauth?.ops ?? [],
    packPlanImpactAvailable: packPlan.body.impact?.available === true,
    packPlanReloadRequired: packPlan.report.reload_required,
    packAppliedExit: packApplied.applied?.body?.exit_code,
    packAppliedCount: packApplied.applied?.body?.report?.changes?.length,
    packsStatus: packsList.status,
    packsCount: packRows.length,
    glmRow: glmPackRow ? {
      kind: glmPackRow.kind, providerName: glmPackRow.provider_name, state: glmPackRow.state,
      credits: glmPackRow.credits_json?.credits, months: glmPackRow.validity_json?.months,
      exempt: glmPackRow.application_json?.exempt_overage, refundable: glmPackRow.refund_json?.refundable,
    } : null,
    kimiRow: kimiPackRow ? {
      kind: kimiPackRow.kind, neverExpires: kimiPackRow.validity_json?.never_expires,
      minAmount: kimiPackRow.limits_json?.min_amount_micros,
      requiresPlan: kimiPackRow.eligibility_json?.requires_active_plan,
    } : null,
    detailStatus: packDetail.status, detailVersion: packDetail.body.pack?.version, detailState: packDetail.body.pack?.state,
    historyStatus: packHistory.status,
    historyVersions: (packHistory.body.versions ?? []).map((row) => [row.version, row.state]),
    missingStatus: packMissing.status, missingError: packMissing.body.error,
    missingVersionsStatus: packMissingVersions.status, missingVersionsError: packMissingVersions.body.error,
    badVersionStatus: packBadVersion.status, badVersionError: packBadVersion.body.error,
    badLimitStatus: packBadLimit.status, badLimitError: packBadLimit.body.error,
    kindFilterCount: (packKindFilter.body.packs ?? []).length,
    backdatedRejected: packBackdated.report.ok === false,
    scopeRejected: packScopeChange.report.ok === false,
    badCreditsRejected: rejectedPlain(packBadCredits),
    badValidityRejected: rejectedPlain(packBadValidity),
    extraFieldRejected: packExtraField.status === 422,
    packV2Exit: packV2.applied?.body?.exit_code,
    packV2Version: packV2.applied?.body?.report?.changes?.[0]?.after?.version,
    packV2ClosedPrevious: packV2.applied?.body?.report?.changes?.[0]?.after?.closed_previous_version,
    auditHasPackOp: Boolean(packAuditRow && packAuditRow.category === "price" && packAuditRow.ops.some((op) => op.op === "credit_pack.publish")),
    ledgerPlanReauthRequired: ledgerPlan.body.reauth?.required === true,
    ledgerPlanReauthOps: ledgerPlan.body.reauth?.ops ?? [],
    ledgerAppliedExit: ledgerApplied.applied?.body?.exit_code,
    ledgerEntriesCount: ledgerEntries.length,
    ledgerEntryTypes: ledgerEntries.map((entry) => entry.entry_type),
    ledgerFilterCount: (ledgerFilterPay.body.entries ?? []).length,
    ledgerBalance: glmBalance ? { available: glmBalance.available_credits, expired: glmBalance.expired_credits } : null,
    ledgerBalancesCount: ledgerBalances.length,
    auditHasAppendOp: Boolean(ledgerAuditRow && ledgerAuditRow.category === "price" && ledgerAuditRow.ops.some((op) => op.op === "credit_ledger.append")),
    simStatus: creditSim.status,
    simCovered: creditSim.body.credits?.covered,
    simShortfall: creditSim.body.credits?.shortfall,
    simExempted: creditSim.body.credits?.exempted,
    simUncovered: creditSim.body.credits?.uncovered,
    simAllocations: (creditSim.body.credits?.allocated ?? []).map((item) => item.credits),
    simBalanceBefore: creditSim.body.credits?.balances_before?.available_credits,
    simBalanceAfter: creditSim.body.credits?.balances_after?.available_credits,
    simLastStep: creditSim.body.credits?.trace?.slice(-1)?.[0]?.step,
    simErrorStatus: creditSimError.status,
    simErrorCode: creditSimError.body.error,
    simReadOnly: ledgerCountBeforeSim === ledgerCountAfterSim,
  };

  // ── 6g. 订阅套餐与持有（V1.2 WP4）：目录发布 / 版本化、持有实例、试算额度扣减与超限路径 ──
  const planOp = (overrides = {}) => ({
    op: "billing_plan.publish",
    id: "glm-coding-lite",
    provider_id: "zhipu",
    product_line: "glm_coding",
    name: "GLM Coding Plan Lite",
    tier: "lite",
    currency: "CNY",
    price_json: { cycle: "month", price_micros: 94000000, term_prices: { quarter: 225600000, year: 733000000 } },
    quotas_json: {
      pools: [
        { id: "5h", credits: 2000, window: "5h", reset: "rolling", shared: true },
        { id: "week", credits: 10000, window: "week", reset: "first_use", shared: true },
      ],
    },
    credit_charge_json: { mode: "coefficient", coefficient_cel: "1.0", off_peak_percent: "50" },
    rate_limits_json: { allowed_models: ["glm-5"], seats: 1, requests_per_5h: 100 },
    overage_json: { mode: "wait", wait_for: "5h" },
    eligibility_json: { key_isolation: "shared" },
    effective_from: V1_AT,
    note: "套餐回归",
    ...overrides,
  });
  const glmTeamPlanOp = (overrides = {}) => planOp({
    id: "glm-coding-team",
    name: "GLM Coding Plan Team",
    tier: "team",
    price_json: { cycle: "month", price_micros: 215000000 },
    quotas_json: {
      pools: [
        { id: "5h", credits: 15000, window: "5h", reset: "rolling" },
        { id: "week", credits: 66000, window: "week", reset: "first_use" },
      ],
      model_groups: [{ id: "glm", models: ["glm-5", "glm-5.3"], pools: ["5h", "week"] }],
    },
    rate_limits_json: { allowed_models: ["glm-5"], seats: 5, max_members: 10 },
    overage_json: { mode: "api_pricing", discount_percent: "90" },
    note: "套餐回归团队",
    ...overrides,
  });
  const kimiPrices = { plus: 19000000, pro: 39000000, max: 79000000, ultra: 159000000 };
  const kimiCredits = { plus: 20000, pro: 40000, max: 80000, ultra: 160000 };
  const kimiPlanOp = (tier, overrides = {}) => planOp({
    id: "kimi-code-" + tier,
    provider_id: "moonshot",
    product_line: "kimi_code",
    name: "Kimi Code " + tier.charAt(0).toUpperCase() + tier.slice(1),
    tier,
    currency: "USD",
    price_json: { cycle: "month", price_micros: kimiPrices[tier], term_prices: { year: kimiPrices[tier] * 10 } },
    quotas_json: { pools: [{ id: "monthly", credits: kimiCredits[tier], window: "month", reset: "billing_cycle", shared: true }] },
    credit_charge_json: { mode: "coefficient", coefficient: "1", unconfirmed: true },
    rate_limits_json: { allowed_models: ["kimi-k2"] },
    overage_json: { mode: "credit_pack", credit_packs_allowed: true },
    eligibility_json: { key_isolation: "shared" },
    note: "Kimi Code " + tier,
    ...overrides,
  });
  const minimaxPrices = { go: 100000000, explore: 200000000, build: 400000000, scale: 800000000 };
  const minimaxCredits = { go: 5000, explore: 15000, build: 40000, scale: 100000 };
  const minimaxPlanOp = (tier, overrides = {}) => {
    const pools = [{ id: "week", credits: minimaxCredits[tier], window: "week", reset: "first_use", carry_over: false, shared: true }];
    const quotas = { pools };
    if (tier !== "scale") {
      pools.unshift({ id: "5h", credits: Math.floor(minimaxCredits[tier] / 3), window: "5h", reset: "rolling" });
      quotas.model_groups = [{ id: "m-plan", models: ["MiniMax-M4", "MiniMax-M3"], pools: ["5h", "week"] }];
    }
    return planOp({
      id: "minimax-m-plan-" + tier,
      provider_id: "minimax",
      product_line: "minimax_m_plan",
      name: "MiniMax M Plan " + tier.charAt(0).toUpperCase() + tier.slice(1),
      tier,
      currency: "USD",
      price_json: { cycle: "year", price_micros: minimaxPrices[tier], buy_get: { buy_months: 10, get_months: 12 } },
      quotas_json: quotas,
      credit_charge_json: { mode: "api_price" },
      rate_limits_json: { allowed_models: ["MiniMax-M4"] },
      overage_json: { mode: "wait", wait_for: "week" },
      eligibility_json: { key_isolation: "isolated" },
      note: "MiniMax " + tier,
      ...overrides,
    });
  };
  const catalogOps = [
    planOp(),
    glmTeamPlanOp(),
    kimiPlanOp("plus"), kimiPlanOp("pro"), kimiPlanOp("max"), kimiPlanOp("ultra"),
    minimaxPlanOp("go"), minimaxPlanOp("explore"), minimaxPlanOp("build"), minimaxPlanOp("scale"),
  ];
  const planPlan = await plan(catalogOps, "价格回归：订阅套餐");
  const planApplied = await applyWithReauth(catalogOps, "价格回归：订阅套餐发布");
  const plansList = await getJson("/api/pricing/plans");
  const planRows = plansList.body.plans ?? [];
  const glmPlanRow = planRows.find((row) => row.id === "glm-coding-lite" && row.version === 1);
  const kimiPlanRow = planRows.find((row) => row.id === "kimi-code-plus");
  const minimaxPlanRow = planRows.find((row) => row.id === "minimax-m-plan-go");
  const planDetail = await getJson("/api/pricing/plans/glm-coding-lite");
  const planHistory = await getJson("/api/pricing/plans/glm-coding-lite/versions");
  const planMissing = await getJson("/api/pricing/plans/no-such-plan");
  const planMissingVersions = await getJson("/api/pricing/plans/no-such-plan/versions");
  const planBadVersion = await getJson("/api/pricing/plans/glm-coding-lite?version=0");
  const planBadLimit = await getJson("/api/pricing/plans?limit=0");
  const planLineFilter = await getJson("/api/pricing/plans?product_line=kimi_code");
  const planProviderFilter = await getJson("/api/pricing/plans?provider_id=zhipu");
  const planBackdated = await plan([planOp({ effective_from: V1_AT })], "价格回归：套餐倒挂");
  const planScopeChange = await plan([planOp({ effective_from: PLAN_LATER, currency: "USD" })], "价格回归：套餐改币种");
  const planBadQuotas = await plan([planOp({ id: "bad-plan", quotas_json: { pools: [] } })], "价格回归：套餐坏额度池");
  const planBadCel = await plan([planOp({ id: "bad-plan", credit_charge_json: { mode: "coefficient", coefficient_cel: "1 +" } })], "价格回归：套餐坏 CEL");
  const planBadOver = await plan([planOp({ id: "bad-plan", overage_json: { mode: "bogus" } })], "价格回归：套餐坏超限");
  const planExtraField = await plan([planOp({ id: "bad-plan", extra: 1 })], "价格回归：套餐多余字段");
  const teamV2 = await applyWithReauth([
    glmTeamPlanOp({ effective_from: V2_AT, effective_to: TEAM_V2_END, overage_json: { mode: "api_pricing", discount_percent: "85" }, note: "团队套餐 v2" }),
  ], "价格回归：团队套餐 v2");
  const planOverlap = await plan([glmTeamPlanOp({ effective_from: PLAN_OVERLAP_AT })], "价格回归：套餐重叠");
  const planV2 = await applyWithReauth([
    planOp({ effective_from: V2_AT, price_json: { cycle: "month", price_micros: 95000000 }, note: "套餐回归 v2" }),
  ], "价格回归：订阅套餐 v2");

  const planPriceApplied = await applyWithReauth([{
    op: "price.publish", id: "glm-5-cny-price", provider_id: "zhipu", model: "glm-5",
    native_format: "openai_chat", currency: "CNY",
    input_price_micros: 2000000, output_price_micros: 8000000, cache_read_price_micros: 500000,
    effective_from: V1_AT,
  }], "价格回归：套餐试算基础价");

  const holdingOp = (overrides = {}) => ({
    op: "billing_plan_holding.upsert",
    id: "hold-glm-lite",
    provider_id: "zhipu",
    plan_id: "glm-coding-lite",
    plan_version: 1,
    provider_account_ref: "acct-lite",
    starts_at: V1_AT,
    ends_at: HOLD_END,
    paid_amount_micros: 94000000,
    auto_renew: false,
    status: "active",
    note: "购买 Lite",
    ...overrides,
  });
  const holdingPlan = await plan([holdingOp()], "价格回归：套餐持有");
  const holdingApplied = await applyWithReauth([
    holdingOp(),
    holdingOp({ id: "hold-glm-team", plan_id: "glm-coding-team", provider_account_ref: "acct-team", paid_amount_micros: 215000000, note: "购买 Team" }),
    holdingOp({ id: "hold-kimi", provider_id: "moonshot", plan_id: "kimi-code-plus", provider_account_ref: "acct-kimi", paid_amount_micros: 19000000, note: "购买 Kimi" }),
    holdingOp({ id: "hold-minimax", provider_id: "minimax", plan_id: "minimax-m-plan-go", provider_account_ref: "acct-mm", paid_amount_micros: 100000000, note: "购买 MiniMax" }),
  ], "价格回归：套餐持有写入");
  const holdingsList = await getJson("/api/pricing/holdings");
  const holdingDetail = await getJson("/api/pricing/holdings/hold-glm-lite");
  const holdingMissing = await getJson("/api/pricing/holdings/no-such-hold");
  const holdingActive = await getJson("/api/pricing/holdings?state=active");
  const holdingScheduled = await getJson("/api/pricing/holdings?state=scheduled");
  const holdingPlanFilter = await getJson("/api/pricing/holdings?plan_id=glm-coding-lite");
  const holdingUpdate = await applyWithReauth([
    holdingOp({ ends_at: HOLD_UPDATE_END, auto_renew: true, note: "持有续费" }),
  ], "价格回归：持有续费");
  const holdingImmutable = await plan([holdingOp({ plan_version: 2 })], "价格回归：持有不可变");
  const holdingScope = await plan([holdingOp({ id: "hold-bad", provider_id: "deepseek", plan_id: "glm-coding-lite" })], "价格回归：持有服务商不符");
  const holdingUnknownPlan = await plan([holdingOp({ id: "hold-bad", plan_version: 99 })], "价格回归：持有未知套餐版本");
  const planAudit = await getJson("/api/changes?category=price&limit=100");
  const planAuditRow = (planAudit.body.changes ?? []).find(
    (row) => Array.isArray(row.ops) && row.ops.some((op) => op.op === "billing_plan.publish")
  );
  const holdingAuditRow = (planAudit.body.changes ?? []).find(
    (row) => Array.isArray(row.ops) && row.ops.some((op) => op.op === "billing_plan_holding.upsert")
  );

  const planSimCountsBefore = sql(ADMIN_DB, "SELECT (SELECT COUNT(*) FROM pricing_changes) || '|' || (SELECT COUNT(*) FROM billing_plans) || '|' || (SELECT COUNT(*) FROM billing_plan_holdings);");
  const planSim = await postJson("/api/pricing/simulate", {
    provider_id: "zhipu", model: "glm-5", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000000 },
    plan_holding_id: "hold-glm-team", credits_needed: 15000,
    plan_window_used: { "5h": 10000, week: 50000 },
  });
  const planSimWait = await postJson("/api/pricing/simulate", {
    provider_id: "zhipu", model: "glm-5", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000000 },
    plan_holding_id: "hold-glm-lite", credits_needed: 3000,
  });
  const planSimIsoError = await postJson("/api/pricing/simulate", {
    provider_id: "minimax", model: "MiniMax-M4", native_format: "openai_chat",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    plan_holding_id: "hold-minimax", credits_needed: 500, context: { key_type: "standard" },
  });
  const planSimScopeError = await postJson("/api/pricing/simulate", {
    provider_id: "deepseek", model: "deepseek-flash", native_format: "anthropic_messages",
    ts: SIM_TS_EVENT, usage: { input_tokens: 1000 },
    plan_holding_id: "hold-glm-team", credits_needed: 1000,
  });
  const planSimCountsAfter = sql(ADMIN_DB, "SELECT (SELECT COUNT(*) FROM pricing_changes) || '|' || (SELECT COUNT(*) FROM billing_plans) || '|' || (SELECT COUNT(*) FROM billing_plan_holdings);");
  out.plans = {
    planPlanOk: planPlan.report.ok === true,
    planPlanReauthRequired: planPlan.body.reauth?.required === true,
    planPlanReauthOps: planPlan.body.reauth?.ops ?? [],
    planPlanImpactAvailable: planPlan.body.impact?.available === true,
    planPlanReloadRequired: planPlan.report.reload_required,
    planAppliedExit: planApplied.applied?.body?.exit_code,
    planAppliedCount: planApplied.applied?.body?.report?.changes?.length,
    plansStatus: plansList.status,
    plansCount: planRows.length,
    glmRow: glmPlanRow ? {
      productLine: glmPlanRow.product_line, tier: glmPlanRow.tier, providerName: glmPlanRow.provider_name,
      state: glmPlanRow.state, priceMicros: glmPlanRow.price_json?.price_micros,
      pools: (glmPlanRow.quotas_json?.pools ?? []).map((pool) => [pool.id, pool.credits]),
      overageMode: glmPlanRow.overage_json?.mode, chargeMode: glmPlanRow.credit_charge_json?.mode,
      eligibility: glmPlanRow.eligibility_json?.key_isolation,
    } : null,
    kimiRow: kimiPlanRow ? {
      tier: kimiPlanRow.tier, currency: kimiPlanRow.currency, priceMicros: kimiPlanRow.price_json?.price_micros,
      overageMode: kimiPlanRow.overage_json?.mode, unconfirmed: kimiPlanRow.credit_charge_json?.unconfirmed,
      credits: kimiPlanRow.quotas_json?.pools?.[0]?.credits,
    } : null,
    minimaxRow: minimaxPlanRow ? {
      tier: minimaxPlanRow.tier, priceMicros: minimaxPlanRow.price_json?.price_micros,
      buyMonths: minimaxPlanRow.price_json?.buy_get?.buy_months, buyGet: Boolean(minimaxPlanRow.price_json?.buy_get),
      eligibility: minimaxPlanRow.eligibility_json?.key_isolation,
      pools: (minimaxPlanRow.quotas_json?.pools ?? []).map((pool) => [pool.id, pool.credits]),
    } : null,
    detailStatus: planDetail.status, detailVersion: planDetail.body.plan?.version, detailState: planDetail.body.plan?.state,
    historyStatus: planHistory.status,
    historyVersions: (planHistory.body.versions ?? []).map((row) => [row.version, row.state]),
    missingStatus: planMissing.status, missingError: planMissing.body.error,
    missingVersionsStatus: planMissingVersions.status, missingVersionsError: planMissingVersions.body.error,
    badVersionStatus: planBadVersion.status, badVersionError: planBadVersion.body.error,
    badLimitStatus: planBadLimit.status, badLimitError: planBadLimit.body.error,
    lineFilterCount: (planLineFilter.body.plans ?? []).length,
    providerFilterCount: (planProviderFilter.body.plans ?? []).length,
    backdatedRejected: planBackdated.report.ok === false,
    scopeRejected: planScopeChange.report.ok === false,
    overlapRejected: planOverlap.report.ok === false,
    badQuotasRejected: rejectedPlain(planBadQuotas),
    badCelRejected: rejectedPlain(planBadCel),
    badOverRejected: rejectedPlain(planBadOver),
    extraFieldRejected: planExtraField.status === 422,
    teamV2Exit: teamV2.applied?.body?.exit_code,
    teamV2Version: teamV2.applied?.body?.report?.changes?.[0]?.after?.version,
    teamV2ClosedPrevious: teamV2.applied?.body?.report?.changes?.[0]?.after?.closed_previous_version,
    planV2Exit: planV2.applied?.body?.exit_code,
    planV2Version: planV2.applied?.body?.report?.changes?.[0]?.after?.version,
    planV2ClosedPrevious: planV2.applied?.body?.report?.changes?.[0]?.after?.closed_previous_version,
    auditHasPlanOp: Boolean(planAuditRow && planAuditRow.category === "price" && planAuditRow.ops.some((op) => op.op === "billing_plan.publish")),
    planPriceAppliedExit: planPriceApplied.applied?.body?.exit_code,
  };
  out.planHoldings = {
    holdPlanReauthRequired: holdingPlan.body.reauth?.required === true,
    holdPlanReauthOps: holdingPlan.body.reauth?.ops ?? [],
    holdPlanImpactAvailable: holdingPlan.body.impact?.available === true,
    holdPlanReloadRequired: holdingPlan.report.reload_required,
    holdAppliedExit: holdingApplied.applied?.body?.exit_code,
    holdAppliedCount: holdingApplied.applied?.body?.report?.changes?.length,
    holdListCount: (holdingsList.body.holdings ?? []).length,
    holdDetailState: holdingDetail.body.holding?.effective_state,
    holdDetailName: holdingDetail.body.holding?.plan_name,
    holdDetailTier: holdingDetail.body.holding?.plan_tier,
    holdDetailProviderRef: holdingDetail.body.holding?.provider_account_ref,
    holdDetailCurrency: holdingDetail.body.holding?.currency,
    holdMissingStatus: holdingMissing.status,
    holdMissingError: holdingMissing.body.error,
    holdActiveCount: (holdingActive.body.holdings ?? []).length,
    holdScheduledCount: (holdingScheduled.body.holdings ?? []).length,
    holdPlanFilterCount: (holdingPlanFilter.body.holdings ?? []).length,
    holdUpdateExit: holdingUpdate.applied?.body?.exit_code,
    holdUpdateAutoRenew: holdingUpdate.applied?.body?.report?.changes?.[0]?.after?.auto_renew,
    holdUpdateEndsAt: holdingUpdate.applied?.body?.report?.changes?.[0]?.after?.ends_at,
    holdUpdateNote: holdingUpdate.applied?.body?.report?.changes?.[0]?.after?.note,
    holdImmutableRejected: holdingImmutable.report.ok === false,
    holdScopeRejected: holdingScope.report.ok === false,
    holdUnknownPlanRejected: holdingUnknownPlan.report.ok === false,
    auditHasHoldingOp: Boolean(holdingAuditRow && holdingAuditRow.category === "price" && holdingAuditRow.ops.some((op) => op.op === "billing_plan_holding.upsert")),
    simStatus: planSim.status,
    simOk: planSim.body.ok === true,
    simState: planSim.body.status,
    simTotal: planSim.body.total_micros,
    simCreditsIsArray: Array.isArray(planSim.body.credits),
    simPlanId: planSim.body.plan?.plan_id,
    simPlanVersion: planSim.body.plan?.plan_version,
    simCreditsConsumed: planSim.body.plan?.credits_consumed,
    simShortfall: planSim.body.plan?.shortfall,
    simExhausted: planSim.body.plan?.quota_exhausted,
    simPools: planSim.body.plan?.applicable_pools,
    simOverageMode: planSim.body.plan?.overage?.mode,
    simOverageAmount: planSim.body.plan?.overage?.amount_micros,
    simOverageTriggered: planSim.body.plan?.overage?.triggered,
    simWaitStatus: planSimWait.status,
    simWaitConsumed: planSimWait.body.plan?.credits_consumed,
    simWaitShortfall: planSimWait.body.plan?.shortfall,
    simWaitBlocked: planSimWait.body.plan?.overage?.blocked,
    simWaitFor: planSimWait.body.plan?.overage?.wait_for,
    simIsoStatus: planSimIsoError.status,
    simIsoCode: planSimIsoError.body.error,
    simScopeStatus: planSimScopeError.status,
    simScopeCode: planSimScopeError.body.error,
    simReadOnly: planSimCountsBefore === planSimCountsAfter,
  };

  // ── 6d. 官方计价草案接口（V1.2 WP5C-2）：只读解析、MiniMax 兜底与坏参数 ──
  const draftCountsBefore = sql(ADMIN_DB, "SELECT (SELECT COUNT(*) FROM model_prices) || '|' || (SELECT COUNT(*) FROM price_rules) || '|' || (SELECT COUNT(*) FROM pricing_changes);");
  const draftDeepseek = await getJson("/api/pricing/official-drafts?provider_id=deepseek&model=deepseek-flash&preset_id=deepseek");
  const draftMini = await getJson("/api/pricing/official-drafts?provider_id=minimax&model=MiniMax-M4");
  const draftBad = await getJson("/api/pricing/official-drafts?provider_id=deepseek");
  const draftCountsAfter = sql(ADMIN_DB, "SELECT (SELECT COUNT(*) FROM model_prices) || '|' || (SELECT COUNT(*) FROM price_rules) || '|' || (SELECT COUNT(*) FROM pricing_changes);");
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
    ruleMode: draftDeepseekItem?.rule?.mode,
    ruleBasePriceId: draftDeepseekItem?.rule?.fields?.base_price_id,
    ruleHasModifier: Boolean(draftDeepseekItem?.rule?.fields?.rule_json?.modifiers?.length),
    priceEffectiveFrom: draftDeepseekItem?.base_price?.fields?.effective_from,
    ruleEffectiveFrom: draftDeepseekItem?.rule?.fields?.effective_from,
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
  await setDateTime(page, "#price-effective-from", PRICE_UI_V4);
  await page.locator("#price-input").fill("550000");
  await page.getByRole("button", { name: "预览变更" }).click();
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "发布价格版本" });
  await dialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const reviewText = await dialog.innerText();
  const confirmBtn = dialog.getByRole("button", { name: "确认并应用" });
  const disabledBefore = await confirmBtn.isDisabled();
  await dialog.locator("#action-confirm-password").fill(TEST_PASSWORD + "-wrong");
  await confirmBtn.click();
  await dialog.getByText("密码不正确。").waitFor({ timeout: 20000 });
  await dialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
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
  // ── 8. 规则集页面 /price-rules：分组、版本历史、详情 Sheet、发布新版本表单 + 二次认证 ──
  await page.goto(BASE + "/price-rules", { waitUntil: "networkidle" });
  await page.getByText("ds-pricing-rule").first().waitFor({ timeout: 20000 });
  const ruleListText = await page.evaluate(() => document.body.innerText);
  const ruleRow = page.locator("tr", { hasText: "ds-pricing-rule" }).first();
  await ruleRow.getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("规则回归 v2").first().waitFor({ timeout: 20000 });
  const ruleHistoryText = await page.evaluate(() => document.body.innerText);
  await ruleRow.getByRole("button", { name: "详情", exact: true }).click();
  await page.getByText("规则详情 · ds-pricing-rule").first().waitFor({ timeout: 20000 });
  await page.getByText("rule_offpeak", { exact: false }).first().waitFor({ timeout: 20000 });
  const ruleDetailText = await page.evaluate(() => document.body.innerText);
  await page.getByRole("button", { name: "关闭" }).click();
  await page.waitForTimeout(300);
  await ruleRow.getByRole("button", { name: "发布新版本" }).click();
  await page.locator("#rule-effective-from").waitFor({ timeout: 20000 });
  await setDateTime(page, "#rule-effective-from", RULE_UI_V3);
  await page.locator("#rule-json").fill(JSON.stringify({
    include_base_price: true,
    modifiers: [{ id: "rule_v3", effect: "multiply", params: { factor: "0.8" } }],
  }, null, 2));
  await page.locator("#rule-note").fill("规则回归 v3");
  await page.getByRole("button", { name: "预览变更" }).click();
  const ruleDialog = page.locator('[role="dialog"]').filter({ hasText: "发布计价规则版本" });
  await ruleDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const ruleReviewText = await ruleDialog.innerText();
  const ruleConfirmBtn = ruleDialog.getByRole("button", { name: "确认并应用" });
  const ruleDisabledBefore = await ruleConfirmBtn.isDisabled();
  await ruleDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await ruleConfirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  if (await doneButton.count()) await doneButton.first().click();
  await page.waitForTimeout(400);
  const ruleV3 = await getJson("/api/pricing/rules/ds-pricing-rule?version=3");
  const ruleV2After = await getJson("/api/pricing/rules/ds-pricing-rule?version=2");
  const ruleVersionsAfter = await getJson("/api/pricing/rules/ds-pricing-rule/versions");
  await page.goto(BASE + "/price-rules", { waitUntil: "networkidle" });
  await page.getByText("ds-pricing-rule").first().waitFor({ timeout: 20000 });
  await page.locator("tr", { hasText: "ds-pricing-rule" }).first().getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("规则回归 v3").first().waitFor({ timeout: 20000 });
  const ruleBodyAfter = await page.evaluate(() => document.body.innerText);
  out.ruleUi = {
    groupVisible: ruleListText.includes("ds-pricing-rule") && ruleListText.includes("deepseek-flash"),
    historyVisible: ruleHistoryText.includes("规则回归 v2") && ruleHistoryText.includes("规则回归 v1") && ruleHistoryText.includes("v2"),
    detailShown: ruleDetailText.includes("规则详情 · ds-pricing-rule") && ruleDetailText.includes("组合规则集") && ruleDetailText.includes("rule_offpeak"),
    reviewHasRuleImpact: ruleReviewText.includes("不涉及（这份变更维护的是规则集）") && ruleReviewText.includes("不需要重载"),
    disabledBefore: ruleDisabledBefore === true,
    appliedVersion: ruleV3.body.rule?.version,
    appliedNote: ruleV3.body.rule?.note,
    appliedModifier: ruleV3.body.rule?.rule_json?.modifiers?.[0]?.id,
    v2ClosedAt: ruleV2After.body.rule?.effective_to,
    historyCount: (ruleVersionsAfter.body.versions ?? []).length,
    pageShowsV3: ruleBodyAfter.includes("规则回归 v3") && ruleBodyAfter.includes("v3"),
  };
  // ── 9. 平台费页面 /provider-fees：分组、版本历史、详情 Sheet、发布新版本表单 + 二次认证 ──
  await page.goto(BASE + "/provider-fees", { waitUntil: "networkidle" });
  await page.getByText("or-card-fee").first().waitFor({ timeout: 20000 });
  const feeListText = await page.evaluate(() => document.body.innerText);
  const feeRow = page.locator("tr", { hasText: "or-card-fee" }).first();
  await feeRow.getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("平台费调价").first().waitFor({ timeout: 20000 });
  const feeHistoryText = await page.evaluate(() => document.body.innerText);
  await feeRow.getByRole("button", { name: "详情", exact: true }).click();
  await page.getByText("平台费详情 · or-card-fee").first().waitFor({ timeout: 20000 });
  await page.getByText("payment_method", { exact: false }).first().waitFor({ timeout: 20000 });
  const feeDetailText = await page.evaluate(() => document.body.innerText);
  await page.getByRole("button", { name: "关闭" }).click();
  await page.waitForTimeout(300);
  await feeRow.getByRole("button", { name: "发布新版本" }).click();
  await page.locator("#fee-effective-from").waitFor({ timeout: 20000 });
  await setDateTime(page, "#fee-effective-from", FEE_UI_V3);
  await page.locator("#fee-effect").fill(JSON.stringify({ percentage: "7", period: "one_time" }, null, 2));
  await page.locator("#fee-note").fill("平台费回归 v3");
  await page.getByRole("button", { name: "预览变更" }).click();
  const feeDialog = page.locator('[role="dialog"]').filter({ hasText: "发布平台费 / BYOK 费版本" });
  await feeDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const feeReviewText = await feeDialog.innerText();
  const feeConfirmBtn = feeDialog.getByRole("button", { name: "确认并应用" });
  const feeDisabledBefore = await feeConfirmBtn.isDisabled();
  await feeDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await feeConfirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  if (await doneButton.count()) await doneButton.first().click();
  await page.waitForTimeout(400);
  const feeV3 = await getJson("/api/pricing/fees/or-card-fee?version=3");
  const feeV2After = await getJson("/api/pricing/fees/or-card-fee?version=2");
  const feeVersionsAfter = await getJson("/api/pricing/fees/or-card-fee/versions");
  await page.goto(BASE + "/provider-fees", { waitUntil: "networkidle" });
  await page.getByText("or-card-fee").first().waitFor({ timeout: 20000 });
  await page.locator("tr", { hasText: "or-card-fee" }).first().getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("平台费回归 v3").first().waitFor({ timeout: 20000 });
  const feeBodyAfter = await page.evaluate(() => document.body.innerText);
  const feeDeleteButtons = await page.getByRole("button", { name: /删除/ }).count();
  out.feeUi = {
    groupVisible: feeListText.includes("or-card-fee") && feeListText.includes("OpenRouter 标准卡平台费"),
    historyVisible: feeHistoryText.includes("平台费调价") && feeHistoryText.includes("平台费回归") && feeHistoryText.includes("v2"),
    detailShown: feeDetailText.includes("平台费详情 · or-card-fee") && feeDetailText.includes("平台费") && feeDetailText.includes("payment_method") && feeDetailText.includes("percentage"),
    reviewHasFeeImpact: feeReviewText.includes("不涉及（这份变更维护的是平台费与 BYOK 费）") && feeReviewText.includes("不需要重载"),
    disabledBefore: feeDisabledBefore === true,
    appliedVersion: feeV3.body.fee?.version,
    appliedNote: feeV3.body.fee?.note,
    appliedPercentage: feeV3.body.fee?.effect_json?.percentage,
    v2ClosedAt: feeV2After.body.fee?.effective_to,
    historyCount: (feeVersionsAfter.body.versions ?? []).length,
    pageShowsV3: feeBodyAfter.includes("平台费回归 v3") && feeBodyAfter.includes("v3"),
    noDeleteButton: feeDeleteButtons === 0,
  };
  // ── 10. 积分包与账本页面 /credit-packs：目录分组、版本历史、详情、余额与流水、发布 v3 + 二次认证 ──
  await page.goto(BASE + "/credit-packs", { waitUntil: "networkidle" });
  await page.getByText("glm-booster-10000").first().waitFor({ timeout: 20000 });
  await page.getByText("余额快照").first().waitFor({ timeout: 20000 });
  await page.getByText("39500", { exact: true }).first().waitFor({ timeout: 20000 });
  await page.getByText("调用扣减", { exact: false }).first().waitFor({ timeout: 20000 });
  const packListText = await page.evaluate(() => document.body.innerText);
  const packRow = page.locator("tr", { hasText: "glm-booster-10000" }).first();
  await packRow.getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("调整面额").first().waitFor({ timeout: 20000 });
  const packHistoryText = await page.evaluate(() => document.body.innerText);
  await packRow.getByRole("button", { name: "详情", exact: true }).click();
  await page.getByText("积分包详情 · glm-booster-10000").first().waitFor({ timeout: 20000 });
  await page.getByText("exempt_overage", { exact: false }).first().waitFor({ timeout: 20000 });
  const packDetailText = await page.evaluate(() => document.body.innerText);
  await page.getByRole("button", { name: "关闭" }).click();
  await page.waitForTimeout(300);
  await packRow.getByRole("button", { name: "发布新版本" }).click();
  await page.locator("#pack-effective-from").waitFor({ timeout: 20000 });
  await setDateTime(page, "#pack-effective-from", PACK_UI_V3);
  await page.locator("#pack-credits_json").fill(JSON.stringify({ mode: "fixed", credits: 15000 }, null, 2));
  await page.locator("#pack-note").fill("积分包回归 v3");
  await page.getByRole("button", { name: "预览变更" }).click();
  const packDialog = page.locator('[role="dialog"]').filter({ hasText: "发布积分包版本" });
  await packDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const packReviewText = await packDialog.innerText();
  const packConfirmBtn = packDialog.getByRole("button", { name: "确认并应用" });
  const packDisabledBefore = await packConfirmBtn.isDisabled();
  await packDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await packConfirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  if (await doneButton.count()) await doneButton.first().click();
  await page.waitForTimeout(400);
  const packV3 = await getJson("/api/pricing/credit-packs/glm-booster-10000?version=3");
  const packV2After = await getJson("/api/pricing/credit-packs/glm-booster-10000?version=2");
  const packVersionsAfter = await getJson("/api/pricing/credit-packs/glm-booster-10000/versions");
  await page.goto(BASE + "/credit-packs", { waitUntil: "networkidle" });
  await page.getByText("glm-booster-10000").first().waitFor({ timeout: 20000 });
  await page.locator("tr", { hasText: "glm-booster-10000" }).first().getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("积分包回归 v3").first().waitFor({ timeout: 20000 });
  const packBodyAfter = await page.evaluate(() => document.body.innerText);
  const packDeleteButtons = await page.getByRole("button", { name: /删除/ }).count();
  out.packUi = {
    groupVisible: packListText.includes("glm-booster-10000") && packListText.includes("GLM 加油包 10,000 积分"),
    historyVisible: packHistoryText.includes("调整面额") && packHistoryText.includes("积分包回归") && packHistoryText.includes("v2"),
    detailShown: packDetailText.includes("积分包详情 · glm-booster-10000") && packDetailText.includes("exempt_overage") && packDetailText.includes("credits_json"),
    balancesShown: packListText.includes("余额快照") && packListText.includes("39500") && packListText.includes("w-glm"),
    ledgerShown: packListText.includes("账本流水") && packListText.includes("调用扣减") && packListText.includes("-500"),
    reviewHasPackImpact: packReviewText.includes("不涉及（这份变更维护的是积分包目录）") && packReviewText.includes("不需要重载"),
    disabledBefore: packDisabledBefore === true,
    appliedVersion: packV3.body.pack?.version,
    appliedNote: packV3.body.pack?.note,
    appliedCredits: packV3.body.pack?.credits_json?.credits,
    v2ClosedAt: packV2After.body.pack?.effective_to,
    historyCount: (packVersionsAfter.body.versions ?? []).length,
    pageShowsV3: packBodyAfter.includes("积分包回归 v3") && packBodyAfter.includes("v3"),
    noDeleteButton: packDeleteButtons === 0,
  };
  // ── 11. 订阅套餐与持有页面 /billing-plans：目录、版本历史、详情、持有实例、发布 v3 + 二次认证 ──
  await page.goto(BASE + "/billing-plans", { waitUntil: "networkidle" });
  await page.getByText("glm-coding-lite").first().waitFor({ timeout: 20000 });
  await page.getByText("套餐持有实例").first().waitFor({ timeout: 20000 });
  await page.getByText("hold-glm-lite", { exact: false }).first().waitFor({ timeout: 20000 });
  const billingPlanListText = await page.evaluate(() => document.body.innerText);
  const billingPlanRow = page.locator("tr", { hasText: "glm-coding-lite" }).first();
  await billingPlanRow.getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("套餐回归 v2").first().waitFor({ timeout: 20000 });
  const billingPlanHistoryText = await page.evaluate(() => document.body.innerText);
  await billingPlanRow.getByRole("button", { name: "详情", exact: true }).click();
  await page.getByText("订阅套餐详情 · glm-coding-lite").first().waitFor({ timeout: 20000 });
  await page.getByText("credit_charge_json", { exact: false }).first().waitFor({ timeout: 20000 });
  const billingPlanDetailText = await page.evaluate(() => document.body.innerText);
  await page.getByRole("button", { name: "关闭" }).click();
  await page.waitForTimeout(300);
  await billingPlanRow.getByRole("button", { name: "发布新版本" }).click();
  await page.locator("#plan-effective-from").waitFor({ timeout: 20000 });
  await setDateTime(page, "#plan-effective-from", PLAN_UI_V3);
  await page.locator("#plan-price_json").fill(JSON.stringify({ cycle: "month", price_micros: 99000000 }, null, 2));
  await page.locator("#plan-note").fill("套餐回归 v3");
  await page.getByRole("button", { name: "预览变更" }).click();
  const billingPlanDialog = page.locator('[role="dialog"]').filter({ hasText: "发布订阅套餐版本" });
  await billingPlanDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const billingPlanReviewText = await billingPlanDialog.innerText();
  const billingPlanConfirmBtn = billingPlanDialog.getByRole("button", { name: "确认并应用" });
  const billingPlanDisabledBefore = await billingPlanConfirmBtn.isDisabled();
  await billingPlanDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await billingPlanConfirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  if (await doneButton.count()) await doneButton.first().click();
  await page.waitForTimeout(400);
  const billingPlanV3 = await getJson("/api/pricing/plans/glm-coding-lite?version=3");
  const billingPlanV2After = await getJson("/api/pricing/plans/glm-coding-lite?version=2");
  const billingPlanVersionsAfter = await getJson("/api/pricing/plans/glm-coding-lite/versions");
  await page.goto(BASE + "/billing-plans", { waitUntil: "networkidle" });
  await page.getByText("glm-coding-lite").first().waitFor({ timeout: 20000 });
  await page.locator("tr", { hasText: "glm-coding-lite" }).first().getByRole("button", { name: /版本历史/ }).click();
  await page.getByText("套餐回归 v3").first().waitFor({ timeout: 20000 });
  const billingPlanBodyAfter = await page.evaluate(() => document.body.innerText);
  const billingPlanDeleteButtons = await page.getByRole("button", { name: /删除/ }).count();
  out.planUi = {
    groupVisible: billingPlanListText.includes("订阅套餐目录") && billingPlanListText.includes("glm-coding-lite") && billingPlanListText.includes("GLM Coding Plan Lite"),
    historyVisible: billingPlanHistoryText.includes("套餐回归 v2") && billingPlanHistoryText.includes("套餐回归") && billingPlanHistoryText.includes("v2"),
    detailShown: billingPlanDetailText.includes("订阅套餐详情 · glm-coding-lite") && billingPlanDetailText.includes("credit_charge_json") && billingPlanDetailText.includes("coefficient_cel"),
    holdingsShown: billingPlanListText.includes("套餐持有实例") && billingPlanListText.includes("hold-glm-lite") && billingPlanListText.includes("glm-coding-lite v1"),
    reviewHasPlanImpact: billingPlanReviewText.includes("不涉及（这份变更维护的是订阅套餐目录）") && billingPlanReviewText.includes("不需要重载"),
    disabledBefore: billingPlanDisabledBefore === true,
    appliedVersion: billingPlanV3.body.plan?.version,
    appliedNote: billingPlanV3.body.plan?.note,
    appliedPrice: billingPlanV3.body.plan?.price_json?.price_micros,
    v2ClosedAt: billingPlanV2After.body.plan?.effective_to,
    historyCount: (billingPlanVersionsAfter.body.versions ?? []).length,
    pageShowsV3: billingPlanBodyAfter.includes("套餐回归 v3") && billingPlanBodyAfter.includes("v3"),
    noDeleteButton: billingPlanDeleteButtons === 0,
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
  priceMigrationAppliedAndIdempotent: out.priceMigration?.applyCode === 0 && out.priceMigration?.applyOk === true && out.priceMigration?.applyInserted === 1 && out.priceMigration?.applyCount === 1 && out.priceMigration?.applyCountMatches === true && out.priceMigration?.applyHashMatches === true && out.priceMigration?.applyMessageOk === true && out.priceMigration?.dbRow === "1|legacy-ds-flash|1|deepseek-legacy|USD|100000|" + LEGACY_AT && out.priceMigration?.rerunCode === 0 && out.priceMigration?.rerunInserted === 0 && out.priceMigration?.rerunIdempotent === true && out.priceMigration?.rerunHashSame === true && out.priceMigration?.mismatchCode === 2 && out.priceMigration?.mismatchRejected === true,
  registryV7RemovesPriceTable: out.migrate?.planCode === 0 && out.migrate?.planPendingV7 === true && out.migrate?.planUnchanged === true && out.migrate?.actualCode === 0 && out.migrate?.actualOk === true && out.migrate?.afterVersion === 13 && out.migrate?.appliedCount === 13 && out.migrate?.hasTable === false && out.migrate?.adminDataKept === true && out.migrate?.rerunNoop === true,
  migratedRowReadable: out.migratedRead?.status === 200 && out.migratedRead?.count === 1 && out.migratedRead?.row?.providerName === "DeepSeek" && out.migratedRead?.row?.model === "deepseek-legacy" && out.migratedRead?.row?.currency === "USD" && out.migratedRead?.row?.input === 100000 && out.migratedRead?.row?.state === "active",
  v1CreateRequiresReauth: out.v1?.planOk === true && out.v1?.reauthRequired === true && JSON.stringify(out.v1?.reauthOps) === JSON.stringify(["price.publish"]) && out.v1?.reloadRequired === false && out.v1?.impactAvailable === true && out.v1?.impactNoModels === true && out.v1?.noProofStatus === 403 && out.v1?.noProofError === "reauth_required" && out.v1?.exit === 0 && out.v1?.version === 1 && out.v1?.row?.providerName === "DeepSeek" && out.v1?.row?.currency === "USD" && out.v1?.row?.effectiveFrom === V1_AT && out.v1?.row?.state === "active" && out.v1?.row?.input === 300000,
  versionsCloseAndOverlap: out.versions?.v2Exit === 0 && out.versions?.v2Version === 2 && out.versions?.v2ClosedPrevious === 1 && out.versions?.v1ClosedAt === V2_AT && out.versions?.v1RatesKept === 300000 && out.versions?.v3Exit === 0 && out.versions?.v3Version === 3 && out.versions?.v2ClosedAt === V3_AT && out.versions?.v3End === V3_END && out.versions?.v1State === "active" && out.versions?.v2State === "scheduled" && out.versions?.v3State === "scheduled",
  validationAndNoDelete: Object.values(out.rejections ?? {}).every((value) => value === true),
  genericFallbackAndCny: out.genericCny?.exit === 0 && out.genericCny?.row?.provider === "" && out.genericCny?.row?.format === "" && out.genericCny?.row?.currency === "CNY" && out.genericCny?.row?.input === 8000000,
  auditCategoryPrice: out.audit?.status === 200 && out.audit?.found === true && out.audit?.category === "price" && out.audit?.result === "applied" && out.audit?.source === "pricing_changes" && out.audit?.hasPriceOp === true,
  simulateBasePriceAndTrace: out.simulate?.baseStatus === 200 && out.simulate?.baseOk === true && out.simulate?.baseState === "priced" && out.simulate?.baseTotal === 900 && out.simulate?.basePriceId === "ds-flash-anthropic" && out.simulate?.basePriceVersion === 1 && JSON.stringify(out.simulate?.baseLines) === JSON.stringify([["input_tokens", 300], ["output_tokens", 600]]) && out.simulate?.baseHasTrace === true,
  simulateRuleCreditsFailClosedAndReadOnly: out.simulate?.ruleStatus === 200 && out.simulate?.ruleState === "priced" && out.simulate?.ruleTotal === 150 && out.simulate?.ruleCredits === 5 && out.simulate?.ruleCreditId === "pts" && (out.simulate?.ruleTags ?? []).includes("modifier:half") && (out.simulate?.ruleTags ?? []).includes("credit:pts") && out.simulate?.unpricedStatus === 200 && out.simulate?.unpricedState === "unpriced" && out.simulate?.unpricedTotal === null && (out.simulate?.unpricedReasons ?? []).length > 0 && out.simulate?.badStatus === 422 && out.simulate?.badError === "pricing_config_invalid" && out.simulate?.readOnly === true,
  rulePublishVersioningAndAudit: out.rules?.planOk === true && out.rules?.planReauthRequired === true && JSON.stringify(out.rules?.planReauthOps) === JSON.stringify(["price_rule.publish"]) && out.rules?.v1Exit === 0 && out.rules?.v1Version === 1 && out.rules?.v1EffectiveFrom === V1_AT && out.rules?.v2Exit === 0 && out.rules?.v2Version === 2 && out.rules?.v2ClosedPrevious === 1 && out.rules?.v1Row?.state === "active" && out.rules?.v1Row?.effectiveTo === V2_AT && out.rules?.v1Row?.providerName === "DeepSeek" && out.rules?.v1Row?.modelType === "rule_set" && out.rules?.v1Row?.baseId === "ds-flash-anthropic" && out.rules?.v1Row?.hasRuleJson === true && out.rules?.v2Row?.state === "scheduled" && out.rules?.v2Row?.effectiveFrom === V2_AT && out.rules?.auditFoundRuleOp === true,
  ruleReadApiAndRejections: out.rules?.detailStatus === 200 && out.rules?.detailVersion === 1 && out.rules?.detailState === "active" && out.rules?.detailV2Version === 2 && out.rules?.detailV2State === "scheduled" && out.rules?.historyStatus === 200 && JSON.stringify(out.rules?.historyVersions) === JSON.stringify([[2, "scheduled"], [1, "active"]]) && out.rules?.missingStatus === 404 && out.rules?.missingError === "price_rule_not_found" && out.rules?.missingVersionsStatus === 404 && out.rules?.missingVersionsError === "price_rule_not_found" && out.rules?.badVersionStatus === 422 && out.rules?.badVersionError === "invalid_version" && out.rules?.badLimitStatus === 422 && out.rules?.badLimitError === "invalid_limit" && out.rules?.backdatedRejected === true && out.rules?.scopeRejected === true && out.rules?.badCelRejected === true && out.rules?.badTypeRejected === true && out.rules?.extraFieldRejected === true,
  ruleSimulationWithStoredRule: out.rules?.simStatus === 200 && out.rules?.simState === "priced" && out.rules?.simTotal === 150 && out.rules?.simCredits === 2 && out.rules?.simRuleSource === "stored" && out.rules?.simRuleId === "ds-pricing-rule" && out.rules?.simRuleVersion === 1 && out.rules?.simBaseId === "ds-flash-anthropic" && out.rules?.simBaseVersion === 1 && (out.rules?.simTags ?? []).includes("modifier:rule_offpeak") && (out.rules?.simTags ?? []).includes("credit:rule_points"),
  officialDraftsAndMinimaxFallback: out.drafts?.status === 200 && out.drafts?.templateVersion === "2026-12-18.1" && out.drafts?.draftId === "deepseek-deepseek-flash" && out.drafts?.sourceKind === "official_template" && out.drafts?.sourceCapturedAt === "2026-12-18" && out.drafts?.sourceUrlHttps === true && out.drafts?.priceMode === "new" && out.drafts?.priceId === "deepseek-deepseek-flash" && out.drafts?.ruleMode === "new" && out.drafts?.ruleBasePriceId === "deepseek-deepseek-flash" && out.drafts?.ruleHasModifier === true && out.drafts?.priceEffectiveFrom === out.drafts?.sampledAt && out.drafts?.ruleEffectiveFrom === out.drafts?.sampledAt && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(out.drafts?.priceEffectiveFrom ?? "") && out.drafts?.reviewReasonsEmpty === true && out.drafts?.needsReview === true && out.drafts?.hasUnmodeled === true && out.drafts?.miniStatus === 200 && out.drafts?.miniDraftId === "minimax-minimax-m4" && out.drafts?.miniPreset === "minimax" && out.drafts?.miniCurrency === "CNY" && out.drafts?.badStatus === 422 && out.drafts?.badError === "invalid_draft_query" && out.drafts?.badField === "model" && out.drafts?.readOnly === true,
  uiFlowAndReauth: out.ui?.migratedRowVisible === true && out.ui?.rowVisible === true && out.ui?.cnyRowVisible === true && out.ui?.historyVisible === true && out.ui?.reviewHasPriceImpact === true && out.ui?.disabledBefore === true && out.ui?.appliedVersion === 4 && out.ui?.appliedInput === 550000 && out.ui?.noDeleteButton === true && out.ui?.passwordNotInPage === true,
  rulePageUiAndPublish: out.ruleUi?.groupVisible === true && out.ruleUi?.historyVisible === true && out.ruleUi?.detailShown === true && out.ruleUi?.reviewHasRuleImpact === true && out.ruleUi?.disabledBefore === true && out.ruleUi?.appliedVersion === 3 && out.ruleUi?.appliedNote === "规则回归 v3" && out.ruleUi?.appliedModifier === "rule_v3" && out.ruleUi?.v2ClosedAt === RULE_UI_V3 && out.ruleUi?.historyCount === 3 && out.ruleUi?.pageShowsV3 === true,
  feePublishVersioningAndAudit: out.fees?.planOk === true && out.fees?.planReauthRequired === true && JSON.stringify(out.fees?.planReauthOps) === JSON.stringify(["provider_fee.publish"]) && out.fees?.planImpactAvailable === true && out.fees?.planNoModels === true && out.fees?.planReloadRequired === false && out.fees?.appliedExit === 0 && out.fees?.appliedCount === 4 && out.fees?.listStatus === 200 && out.fees?.rowsCount === 4 && out.fees?.cardRow?.state === "active" && out.fees?.cardRow?.providerName === "OpenRouter" && out.fees?.cardRow?.chargeTo === "on_top" && out.fees?.cardRow?.stackGroup === "openrouter-topup" && out.fees?.cardRow?.effectPercentage === "5.5" && out.fees?.cardRow?.conditionMethod === "card" && out.fees?.byokRow?.feeType === "byok_fee" && out.fees?.byokRow?.basis === "byok_cost" && out.fees?.byokRow?.chargeTo === "credit_balance" && out.fees?.byokRow?.waiver === 25000000000 && out.fees?.byokRow?.period === "month" && out.fees?.v2Exit === 0 && out.fees?.v2Version === 2 && out.fees?.v2ClosedPrevious === 1 && out.fees?.auditFoundFeeOp === true,
  feeReadApiAndRejections: out.fees?.detailStatus === 200 && out.fees?.detailVersion === 1 && out.fees?.detailState === "active" && out.fees?.historyStatus === 200 && JSON.stringify(out.fees?.historyVersions) === JSON.stringify([[1, "active"]]) && out.fees?.missingStatus === 404 && out.fees?.missingError === "provider_fee_not_found" && out.fees?.missingVersionsStatus === 404 && out.fees?.missingVersionsError === "provider_fee_not_found" && out.fees?.badVersionStatus === 422 && out.fees?.badVersionError === "invalid_version" && out.fees?.badLimitStatus === 422 && out.fees?.badLimitError === "invalid_limit" && out.fees?.byokFilterCount === 1 && out.fees?.backdatedRejected === true && out.fees?.scopeRejected === true && out.fees?.badEffectRejected === true && out.fees?.badConditionRejected === true && out.fees?.extraFieldRejected === true,
  feeSimulationMinimumWaiverAndErrors: out.fees?.simLowStatus === 200 && out.fees?.simLowFee === 800000 && out.fees?.simLowMatched === true && ["condition","waiver","percentage","minimum","charge_to"].every((s) => (out.fees?.simLowSteps ?? []).includes(s)) && out.fees?.simLowChargeTo === "on_top" && out.fees?.simHighFee === 5500000 && out.fees?.simCryptoFee === 5000000 && out.fees?.simBusinessFee === 8000000 && out.fees?.simMissMatched === false && out.fees?.simMissFee === 0 && out.fees?.simMissResultMet === false && out.fees?.simByokFee === 250000000 && out.fees?.simByokWaiver === 25000000000 && out.fees?.simByokEffectiveBasis === 5000000000 && out.fees?.simByokChargeTo === "credit_balance" && out.fees?.simByokPeriod === "month" && out.fees?.simByokPeriodKey === SIM_PERIOD_KEY && out.fees?.simNoBasisStatus === 422 && out.fees?.simNoBasisError === "invalid_simulate_request" && out.fees?.simUnknownStatus === 422 && out.fees?.simUnknownError === "pricing_fee_not_found" && out.fees?.simWrongScopeStatus === 422 && out.fees?.simWrongScopeError === "pricing_fee_scope_mismatch" && out.fees?.simReadOnly === true,
  feePageUiAndPublish: out.feeUi?.groupVisible === true && out.feeUi?.historyVisible === true && out.feeUi?.detailShown === true && out.feeUi?.reviewHasFeeImpact === true && out.feeUi?.disabledBefore === true && out.feeUi?.appliedVersion === 3 && out.feeUi?.appliedNote === "平台费回归 v3" && out.feeUi?.appliedPercentage === "7" && out.feeUi?.v2ClosedAt === FEE_UI_V3 && out.feeUi?.historyCount === 3 && out.feeUi?.pageShowsV3 === true && out.feeUi?.noDeleteButton === true,
  creditPackPublishVersioningAndAudit: out.creditPacks?.packPlanOk === true && out.creditPacks?.packPlanReauthRequired === true && JSON.stringify(out.creditPacks?.packPlanReauthOps) === JSON.stringify(["credit_pack.publish"]) && out.creditPacks?.packPlanImpactAvailable === true && out.creditPacks?.packPlanReloadRequired === false && out.creditPacks?.packAppliedExit === 0 && out.creditPacks?.packAppliedCount === 4 && out.creditPacks?.packsStatus === 200 && out.creditPacks?.packsCount === 4 && out.creditPacks?.glmRow?.kind === "pack" && out.creditPacks?.glmRow?.providerName === "智谱 GLM" && out.creditPacks?.glmRow?.state === "active" && out.creditPacks?.glmRow?.credits === 10000 && out.creditPacks?.glmRow?.months === 2 && out.creditPacks?.glmRow?.exempt === true && out.creditPacks?.glmRow?.refundable === true && out.creditPacks?.kimiRow?.kind === "extra_usage" && out.creditPacks?.kimiRow?.neverExpires === true && out.creditPacks?.kimiRow?.minAmount === 10000000 && out.creditPacks?.kimiRow?.requiresPlan === true && out.creditPacks?.packV2Exit === 0 && out.creditPacks?.packV2Version === 2 && out.creditPacks?.packV2ClosedPrevious === 1 && out.creditPacks?.auditHasPackOp === true,
  creditPackReadApiAndRejections: out.creditPacks?.detailStatus === 200 && out.creditPacks?.detailVersion === 1 && out.creditPacks?.detailState === "active" && out.creditPacks?.historyStatus === 200 && JSON.stringify(out.creditPacks?.historyVersions) === JSON.stringify([[1, "active"]]) && out.creditPacks?.missingStatus === 404 && out.creditPacks?.missingError === "credit_pack_not_found" && out.creditPacks?.missingVersionsStatus === 404 && out.creditPacks?.missingVersionsError === "credit_pack_not_found" && out.creditPacks?.badVersionStatus === 422 && out.creditPacks?.badVersionError === "invalid_version" && out.creditPacks?.badLimitStatus === 422 && out.creditPacks?.badLimitError === "invalid_limit" && out.creditPacks?.kindFilterCount === 1 && out.creditPacks?.backdatedRejected === true && out.creditPacks?.scopeRejected === true && out.creditPacks?.badCreditsRejected === true && out.creditPacks?.badValidityRejected === true && out.creditPacks?.extraFieldRejected === true,
  creditLedgerAndSimulation: out.creditPacks?.ledgerPlanReauthRequired === true && JSON.stringify(out.creditPacks?.ledgerPlanReauthOps) === JSON.stringify(["credit_ledger.append"]) && out.creditPacks?.ledgerAppliedExit === 0 && out.creditPacks?.ledgerEntriesCount === 3 && JSON.stringify(out.creditPacks?.ledgerEntryTypes) === JSON.stringify(["deduct", "topup", "topup"]) && out.creditPacks?.ledgerFilterCount === 1 && out.creditPacks?.ledgerBalance?.available === 39500 && out.creditPacks?.ledgerBalance?.expired === 0 && out.creditPacks?.ledgerBalancesCount === 1 && out.creditPacks?.auditHasAppendOp === true && out.creditPacks?.simStatus === 200 && out.creditPacks?.simCovered === 39500 && out.creditPacks?.simShortfall === 10500 && out.creditPacks?.simExempted === 10500 && out.creditPacks?.simUncovered === 0 && JSON.stringify(out.creditPacks?.simAllocations) === JSON.stringify([9500, 30000]) && out.creditPacks?.simBalanceBefore === 39500 && out.creditPacks?.simBalanceAfter === 0 && out.creditPacks?.simLastStep === "exempt" && out.creditPacks?.simErrorStatus === 422 && out.creditPacks?.simErrorCode === "invalid_simulate_request" && out.creditPacks?.simReadOnly === true,
  creditPackPageUiAndPublish: out.packUi?.groupVisible === true && out.packUi?.historyVisible === true && out.packUi?.detailShown === true && out.packUi?.balancesShown === true && out.packUi?.ledgerShown === true && out.packUi?.reviewHasPackImpact === true && out.packUi?.disabledBefore === true && out.packUi?.appliedVersion === 3 && out.packUi?.appliedNote === "积分包回归 v3" && out.packUi?.appliedCredits === 15000 && out.packUi?.v2ClosedAt === PACK_UI_V3 && out.packUi?.historyCount === 3 && out.packUi?.pageShowsV3 === true && out.packUi?.noDeleteButton === true,
  planPublishVersioningAndAudit: out.plans?.planPlanOk === true && out.plans?.planPlanReauthRequired === true && JSON.stringify(out.plans?.planPlanReauthOps) === JSON.stringify(["billing_plan.publish"]) && out.plans?.planPlanImpactAvailable === true && out.plans?.planPlanReloadRequired === false && out.plans?.planAppliedExit === 0 && out.plans?.planAppliedCount === 10 && out.plans?.plansStatus === 200 && out.plans?.plansCount === 10 && out.plans?.glmRow?.productLine === "glm_coding" && out.plans?.glmRow?.tier === "lite" && out.plans?.glmRow?.providerName === "智谱 GLM" && out.plans?.glmRow?.state === "active" && out.plans?.glmRow?.priceMicros === 94000000 && JSON.stringify(out.plans?.glmRow?.pools) === JSON.stringify([["5h",2000],["week",10000]]) && out.plans?.glmRow?.overageMode === "wait" && out.plans?.glmRow?.chargeMode === "coefficient" && out.plans?.glmRow?.eligibility === "shared" && out.plans?.kimiRow?.tier === "plus" && out.plans?.kimiRow?.currency === "USD" && out.plans?.kimiRow?.priceMicros === 19000000 && out.plans?.kimiRow?.overageMode === "credit_pack" && out.plans?.kimiRow?.unconfirmed === true && out.plans?.kimiRow?.credits === 20000 && out.plans?.minimaxRow?.tier === "go" && out.plans?.minimaxRow?.priceMicros === 100000000 && out.plans?.minimaxRow?.buyMonths === 10 && out.plans?.minimaxRow?.buyGet === true && out.plans?.minimaxRow?.eligibility === "isolated" && JSON.stringify(out.plans?.minimaxRow?.pools) === JSON.stringify([["5h",1666],["week",5000]]) && out.plans?.teamV2Exit === 0 && out.plans?.teamV2Version === 2 && out.plans?.teamV2ClosedPrevious === 1 && out.plans?.planV2Exit === 0 && out.plans?.planV2Version === 2 && out.plans?.planV2ClosedPrevious === 1 && out.plans?.auditHasPlanOp === true && out.plans?.planPriceAppliedExit === 0,
  planReadApiAndRejections: out.plans?.detailStatus === 200 && out.plans?.detailVersion === 1 && out.plans?.detailState === "active" && out.plans?.historyStatus === 200 && JSON.stringify(out.plans?.historyVersions) === JSON.stringify([[1, "active"]]) && out.plans?.missingStatus === 404 && out.plans?.missingError === "billing_plan_not_found" && out.plans?.missingVersionsStatus === 404 && out.plans?.missingVersionsError === "billing_plan_not_found" && out.plans?.badVersionStatus === 422 && out.plans?.badVersionError === "invalid_version" && out.plans?.badLimitStatus === 422 && out.plans?.badLimitError === "invalid_limit" && out.plans?.lineFilterCount === 4 && out.plans?.providerFilterCount === 2 && out.plans?.backdatedRejected === true && out.plans?.scopeRejected === true && out.plans?.overlapRejected === true && out.plans?.badQuotasRejected === true && out.plans?.badCelRejected === true && out.plans?.badOverRejected === true && out.plans?.extraFieldRejected === true,
  planHoldingsAndLifecycle: out.planHoldings?.holdPlanReauthRequired === true && JSON.stringify(out.planHoldings?.holdPlanReauthOps) === JSON.stringify(["billing_plan_holding.upsert"]) && out.planHoldings?.holdPlanImpactAvailable === true && out.planHoldings?.holdPlanReloadRequired === false && out.planHoldings?.holdAppliedExit === 0 && out.planHoldings?.holdAppliedCount === 4 && out.planHoldings?.holdListCount === 4 && out.planHoldings?.holdDetailState === "active" && out.planHoldings?.holdDetailName === "GLM Coding Plan Lite" && out.planHoldings?.holdDetailTier === "lite" && out.planHoldings?.holdDetailProviderRef === "acct-lite" && out.planHoldings?.holdDetailCurrency === "CNY" && out.planHoldings?.holdMissingStatus === 404 && out.planHoldings?.holdMissingError === "billing_plan_holding_not_found" && out.planHoldings?.holdActiveCount === 4 && out.planHoldings?.holdScheduledCount === 0 && out.planHoldings?.holdPlanFilterCount === 1 && out.planHoldings?.holdUpdateExit === 0 && out.planHoldings?.holdUpdateAutoRenew === true && out.planHoldings?.holdUpdateEndsAt === HOLD_UPDATE_END && out.planHoldings?.holdUpdateNote === "持有续费" && out.planHoldings?.holdImmutableRejected === true && out.planHoldings?.holdScopeRejected === true && out.planHoldings?.holdUnknownPlanRejected === true && out.planHoldings?.auditHasHoldingOp === true,
  planSimulationQuotaAndOverage: out.planHoldings?.simStatus === 200 && out.planHoldings?.simOk === true && out.planHoldings?.simState === "priced" && out.planHoldings?.simTotal === 2000000 && out.planHoldings?.simCreditsIsArray === true && out.planHoldings?.simPlanId === "glm-coding-team" && out.planHoldings?.simPlanVersion === 1 && out.planHoldings?.simCreditsConsumed === 5000 && out.planHoldings?.simShortfall === 10000 && out.planHoldings?.simExhausted === true && JSON.stringify(out.planHoldings?.simPools) === JSON.stringify(["5h","week"]) && out.planHoldings?.simOverageMode === "api_pricing" && out.planHoldings?.simOverageAmount === 1200000 && out.planHoldings?.simOverageTriggered === true && out.planHoldings?.simWaitStatus === 200 && out.planHoldings?.simWaitConsumed === 2000 && out.planHoldings?.simWaitShortfall === 1000 && out.planHoldings?.simWaitBlocked === true && out.planHoldings?.simWaitFor === "5h" && out.planHoldings?.simIsoStatus === 422 && out.planHoldings?.simIsoCode === "plan_key_isolation" && out.planHoldings?.simScopeStatus === 422 && out.planHoldings?.simScopeCode === "plan_scope_mismatch" && out.planHoldings?.simReadOnly === true,
  planPageUiAndPublish: out.planUi?.groupVisible === true && out.planUi?.historyVisible === true && out.planUi?.detailShown === true && out.planUi?.holdingsShown === true && out.planUi?.reviewHasPlanImpact === true && out.planUi?.disabledBefore === true && out.planUi?.appliedVersion === 3 && out.planUi?.appliedNote === "套餐回归 v3" && out.planUi?.appliedPrice === 99000000 && out.planUi?.v2ClosedAt === PLAN_UI_V3 && out.planUi?.historyCount === 3 && out.planUi?.pageShowsV3 === true && out.planUi?.noDeleteButton === true,
  changesPagePriceDiff: out.changesUi?.rendered === true && out.changesUi?.noCrash === true && out.changesUi?.hasPriceDiffToggle === true && out.changesUi?.expandedPriceDiff === true,
  zeroLeakAndCleanup: out.zeroLeak?.logNoPassword === true && out.cleaned === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
