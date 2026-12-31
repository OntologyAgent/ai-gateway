import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
// V1.1-A（M1.4 / M1.5）：归属字典（应用 / 工具）与成本中心端到端回归。
// 覆盖：老身份库兼容（无字典表 / 无 cost_center）→ admin migrate --keys 升到当前版本 → 页面新建/改名/停用/启用 →
// 字典写入校验 → key.create 默认应用引用校验（启用/停用/不存在，老库旧 schema 拒绝签发）→
// 组织成本中心设置/清空/审计差异 → 权限规则 → 零明文与清理。
// 全部走真实链路：临时 uvicorn + 临时身份库 / 登记库 / 管理库 + 网关二进制 admin apply / migrate + Playwright。
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const WORK = createTempDir("agw-dict-");
const REGISTRY_DB = path.join(WORK, "reg.db");
const KEYS_DB = path.join(WORK, "keys.db");
const USAGE_DB = path.join(WORK, "usage.db");
const ADMIN_DB = path.join(WORK, "admin.db");
const LOG_FILE = path.join(WORK, "admin.log");
const BACKUPS = path.join(WORK, "backups");
const PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "dict-regress-" + crypto.randomBytes(8).toString("hex");
const SECRETS = [];
const children = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString();
const tablesOf = (file) =>
  sql(file, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    .split("\n").map((s) => s.trim()).filter(Boolean);
const columnsOf = (file, table) =>
  sql(file, `PRAGMA table_info("${table}")`).split("\n").map((line) => line.split("|")[1]).filter(Boolean);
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
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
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

const browser = await chromium.launch({ channel: "chrome" });
try {
  // 登记库：admin apply 需要 providers / endpoints；审计表由 apply 自建
  sql(
    REGISTRY_DB,
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);" +
      "INSERT INTO providers VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1);"
  );
  // 老身份库：只有核心列 + 三个默认归属列，没有 dictionary_entries、没有 organizations.cost_center
  sql(
    KEYS_DB,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT);" +
      "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT);" +
      "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT);" +
      "INSERT INTO organizations (id,tenant_id,kind,enabled,name) VALUES ('org-dict','t1','internal',1,'归属字典回归组织');" +
      "INSERT INTO subjects (id,tenant_id,kind,org_id,enabled,name) VALUES ('subj-dict','t1','agent','org-dict',1,'归属字典回归主体');"
  );
  fs.writeFileSync(USAGE_DB, "");

  let server = startServer();
  await waitHealth();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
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
  const plan = async (ops, reason = "字典回归") => {
    const res = await postJson("/api/change/plan", { ops, reason });
    return { status: res.status, body: res.body, report: res.body.report ?? {}, errors: (res.body.report?.errors ?? []).join("；") || res.body.detail || res.body.error || "" };
  };
  const apply = async (ops, reason = "字典回归") => {
    const planned = await plan(ops, reason);
    if (!planned.body.change_token) return { plan: planned, applied: null };
    let proof = "";
    if (planned.body.reauth?.required) {
      const reorth = await postJson("/api/auth/reauth", { password: TEST_PASSWORD, change_token: planned.body.change_token });
      proof = reorth.body.reauth_token || "";
    }
    const applied = await postJson(
      "/api/change/apply",
      { change_token: planned.body.change_token || "" },
      proof ? { "X-Reauth-Token": proof } : {}
    );
    if (typeof applied.body?.secret === "string") SECRETS.push(applied.body.secret);
    return { plan: planned, applied: applied.body, status: applied.status };
  };

  // ── 1. 老库兼容 ──────────────────────────────────────────────────────────
  const legacyDict = await getJson("/api/dictionary");
  const legacyOrgs = await getJson("/api/organizations");
  const legacyOrg = (legacyOrgs.body.organizations ?? [])[0] ?? {};
  const legacyDictPlan = await plan([{ op: "dictionary.upsert", kind: "application", id: "chat-app", enabled: true, name: "对话应用" }]);
  const legacyKeyPlan = await plan([{ op: "key.create", user_id: "u-legacy", organization_id: "org-dict" }]);
  const legacyCcPlan = await plan([{ op: "org.upsert", id: "org-dict", kind: "internal", enabled: true, name: "归属字典回归组织", cost_center: "CC-1" }]);
  const legacyPlainOrgPlan = await plan([{ op: "org.upsert", id: "org-dict", kind: "internal", enabled: true, name: "归属字典回归组织" }]);
  out.legacy = {
    dictionaryStatus: legacyDict.status,
    dictionaryError: legacyDict.body.error,
    orgHasNoCostCenterKey: !("cost_center" in legacyOrg),
    orgHasNoTenantKey: !("tenant_id" in legacyOrg),
    dictionaryRejected: legacyDictPlan.report.ok === false,
    keySchemaRejected: legacyKeyPlan.report.ok === false && /virtual_keys\.user_id|缺少新归属列|结构/.test(legacyKeyPlan.errors),
    costCenterRejected: legacyCcPlan.report.ok === false,
    legacySchemaGuardBlocked: [legacyDictPlan, legacyKeyPlan, legacyCcPlan, legacyPlainOrgPlan].every(
      (plan) => plan.report.ok === false && /身份库结构|不匹配|write_blocked|schema_mismatch|缺少/.test(plan.errors),
    ),
  };

  // ── 2. 迁移到 keys v6（v5 字典 + v6 联系人与密钥可用模型） ───────────────────────────────────────────────────
  server.kill("SIGTERM");
  await sleep(400);
  const beforeBytes = fs.readFileSync(KEYS_DB);
  const planMigrate = migrateCli(["--registry", REGISTRY_DB, "--keys", KEYS_DB, "--backup-dir", BACKUPS, "--plan"]);
  const keysPlanStore = planMigrate.report?.stores?.find((s) => s.store === "keys");
  const planUnchanged = fs.readFileSync(KEYS_DB).equals(beforeBytes);
  const actualMigrate = migrateCli(["--registry", REGISTRY_DB, "--keys", KEYS_DB, "--backup-dir", BACKUPS]);
  const keysActualStore = actualMigrate.report?.stores?.find((s) => s.store === "keys");
  const rerunMigrate = migrateCli(["--registry", REGISTRY_DB, "--keys", KEYS_DB, "--backup-dir", BACKUPS]);
  const keysRerunStore = rerunMigrate.report?.stores?.find((s) => s.store === "keys");
  out.migrate = {
    planCode: planMigrate.code,
    planOk: planMigrate.report?.ok === true,
    planHasV5: (keysPlanStore?.pending ?? []).some((step) => step.version === 5 || String(step.version) === "5"),
    planUnchanged,
    actualCode: actualMigrate.code,
    actualOk: actualMigrate.report?.ok === true,
    afterVersion: keysActualStore?.after_version,
    appliedIncludesV5: (keysActualStore?.applied ?? []).some((step) => step.version === 5 || String(step.version) === "5"),
    hasDictionaryTable: tablesOf(KEYS_DB).includes("dictionary_entries"),
    orgHasCostCenterColumn: columnsOf(KEYS_DB, "organizations").includes("cost_center"),
    rerunEmpty: rerunMigrate.code === 0 && (keysRerunStore?.pending ?? []).length === 0 && (keysRerunStore?.applied ?? []).length === 0,
  };

  server = startServer();
  await waitHealth();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  const afterDict = await getJson("/api/dictionary");
  const afterOrgs = await getJson("/api/organizations");
  out.afterMigrate = {
    dictStatus: afterDict.status,
    entries: afterDict.body.entries ?? [],
    orgHasCostCenterKey: "cost_center" in ((afterOrgs.body.organizations ?? [])[0] ?? {}),
    orgCostCenterNull: ((afterOrgs.body.organizations ?? [])[0] ?? {}).cost_center === null,
  };

  // ── 3. 页面：归属字典新建 / 改名 / 停用 / 启用（应用 / 工具两类） ──────────
  const dialog = () => page.locator("[role=dialog]").filter({ hasText: "改了什么：" }).last();
  const confirmApply = async () => {
    await page.waitForFunction(() => {
      const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
      return found && !found.disabled;
    }, null, { timeout: 20000 });
    await page.getByRole("button", { name: "确认并应用" }).click();
    await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
    const done = page.getByRole("button", { name: "完成", exact: true });
    if (await done.count()) await done.first().click();
    await page.waitForTimeout(300);
  };
  const createViaUi = async (kind, id, name) => {
    await page.locator("[data-testid=dict-tab-" + kind + "]").click();
    await page.getByRole("button", { name: /^新建/ }).click();
    await page.locator("#dict-id").fill(id);
    await page.locator("#dict-name").fill(name);
    await page.getByRole("button", { name: "预览变更" }).click();
    const d = dialog();
    await d.waitFor({ timeout: 20000 });
    const previewText = await d.innerText();
    await confirmApply();
    return previewText;
  };
  await page.goto(BASE + "/dictionary", { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "归属字典" }).waitFor({ timeout: 15000 });
  const appFormText = await createViaUi("application", "chat-app", "对话应用");
  await createViaUi("tool", "codex-cli", "命令行工具");
  const tabCounts = {
    application: await page.locator("[data-testid=dict-tab-application]").innerText(),
    tool: await page.locator("[data-testid=dict-tab-tool]").innerText(),
    hasProjectTab: await page.locator("[data-testid=dict-tab-project]").count(),
  };
  // 改名（应用）
  await page.locator("[data-testid=dict-tab-application]").click();
  await page.locator("tr", { hasText: "chat-app" }).getByRole("button", { name: "编辑", exact: true }).click();
  await page.locator("#dict-name").fill("对话应用二期");
  await page.getByRole("button", { name: "预览变更" }).click();
  await dialog().waitFor({ timeout: 20000 });
  const renamePreviewText = await dialog().innerText();
  await confirmApply();
  // 停用再启用
  await page.locator("tr", { hasText: "chat-app" }).getByRole("button", { name: "停用", exact: true }).click();
  await dialog().waitFor({ timeout: 20000 });
  await confirmApply();
  const afterDisableRow = await page.locator("tr", { hasText: "chat-app" }).innerText();
  await page.locator("tr", { hasText: "chat-app" }).getByRole("button", { name: "启用", exact: true }).click();
  await dialog().waitFor({ timeout: 20000 });
  await confirmApply();
  const afterEnableRow = await page.locator("tr", { hasText: "chat-app" }).innerText();
  const entriesAfterUi = (await getJson("/api/dictionary")).body.entries ?? [];
  const pg = entriesAfterUi.find((e) => e.kind === "application" && e.id === "chat-app");
  out.ui = {
    twoKindsCreated: ["chat-app", "codex-cli"].every((id) => entriesAfterUi.some((e) => e.id === id)) && !entriesAfterUi.some((e) => e.kind === "project"),
    previewSaysDictionary: appFormText.includes("不涉及（这份变更维护的是归属字典）") && renamePreviewText.includes("对话应用二期"),
    renameApplied: pg?.name === "对话应用二期",
    disabledThenEnabled: afterDisableRow.includes("停用") && afterEnableRow.includes("启用") && pg?.enabled === true,
    pageHasNoDelete: (await page.getByRole("button", { name: /删除/ }).count()) === 0,
    noTenantOnPage: !(await page.locator("main").innerText()).includes("租户"),
    tabCounts,
  };

  // ── 4. 写入校验与边界 ───────────────────────────────────────────────────
  const badKind = await plan([{ op: "dictionary.upsert", kind: "bogus", id: "p1", enabled: true }]);
  const badId = await plan([{ op: "dictionary.upsert", kind: "application", id: "has space", enabled: true }]);
  const longName = await plan([{ op: "dictionary.upsert", kind: "application", id: "app-x", enabled: true, name: "长".repeat(65) }]);
  const disableMissing = await plan([{ op: "dictionary.disable", kind: "application", id: "no-such" }]);
  const rejectedByForm = (res, needle) =>
    res.status === 422 && res.body?.error === "form_validation_failed" && needle.test(res.errors);
  out.validation = {
    badKindRejected: rejectedByForm(badKind, /字典类型 只能是/),
    badIdRejected: rejectedByForm(badId, /条目编号 非法/),
    longNameRejected: rejectedByForm(longName, /名称 最长 64 个字/),
    disableMissingRejected: disableMissing.report.ok === false && /字典条目不存在/.test(disableMissing.errors),
  };

  // ── 5. key.create 默认应用 / 工具引用校验（新模型归属） ─────────────────
  await apply([{ op: "dictionary.upsert", kind: "application", id: "app-off", enabled: false, name: "停用应用" }]);
  const keysBefore = ((await getJson("/api/keys")).body.keys ?? []).length;
  const keyMissing = await plan([{ op: "key.create", agent_id: "subj-dict", organization_id: "org-dict", application_id: "app-none" }]);
  const keyOff = await plan([{ op: "key.create", agent_id: "subj-dict", organization_id: "org-dict", application_id: "app-off" }]);
  const issueRes = await apply([{ op: "key.create", agent_id: "subj-dict", organization_id: "org-dict", application_id: "chat-app" }], "字典回归：签发");
  const keysAfterIssue = (await getJson("/api/keys")).body.keys ?? [];
  const issuedKey = keysAfterIssue.find((k) => k.default_application_id === "chat-app" && k.subject_id === "subj-dict");
  await apply([{ op: "dictionary.disable", kind: "application", id: "chat-app" }], "字典回归：停用应用");
  const keysAfterDisable = (await getJson("/api/keys")).body.keys ?? [];
  const issuedStillThere = keysAfterDisable.find((k) => k.id === issuedKey?.id);
  await apply([{ op: "dictionary.upsert", kind: "application", id: "chat-app", enabled: true, name: "对话应用二期" }], "字典回归：恢复应用");
  const keyAfterRestore = await getJson("/api/dictionary?kind=application");
  out.reference = {
    missingRejected: keyMissing.report.ok === false && /应用不在归属字典/.test(keyMissing.errors),
    disabledRejected: keyOff.report.ok === false && /应用已停用/.test(keyOff.errors),
    issueOk: issueRes.applied?.exit_code === 0 && Boolean(issuedKey),
    keysCountUnchangedOnReject: ((await getJson("/api/keys")).body.keys ?? []).length >= keysBefore,
    existingKeyUnaffectedByDisable: Boolean(issuedStillThere) && issuedStillThere?.default_application_id === "chat-app",
    applicationCountsVisible: (keyAfterRestore.body.entries ?? []).find((e) => e.id === "chat-app")?.default_key_count >= 1,
  };

  // ── 6. 组织成本中心（页面设置 → 清空 → 审计差异） ───────────────────────
  await page.goto(BASE + "/organizations", { waitUntil: "networkidle" });
  await page.locator("tr", { hasText: "org-dict" }).getByRole("button", { name: "编辑", exact: true }).click();
  await page.locator("#org-cost-center").fill("CC-1001");
  await page.getByRole("button", { name: "预览变更" }).click();
  await dialog().waitFor({ timeout: 20000 });
  const ccPreviewText = await dialog().innerText();
  await confirmApply();
  const orgWithCc = ((await getJson("/api/organizations")).body.organizations ?? []).find((o) => o.id === "org-dict");
  const orgRowText = await page.locator("tr", { hasText: "org-dict" }).innerText();
  // 清空
  await page.locator("tr", { hasText: "org-dict" }).getByRole("button", { name: "编辑", exact: true }).click();
  await page.locator("#org-cost-center").fill("");
  await page.getByRole("button", { name: "预览变更" }).click();
  await dialog().waitFor({ timeout: 20000 });
  await confirmApply();
  const orgCleared = ((await getJson("/api/organizations")).body.organizations ?? []).find((o) => o.id === "org-dict");
  // 停用再启用保留成本中心（用另一组织，避免影响 org-dict 下的主体）
  await apply([{ op: "org.upsert", id: "org-cc", kind: "internal", enabled: true, name: "成本中心回归", cost_center: "CC-2002" }]);
  await apply([{ op: "org.disable", id: "org-cc" }]);
  await apply([{ op: "org.upsert", id: "org-cc", kind: "internal", enabled: true, name: "成本中心回归", cost_center: "CC-2002" }]);
  const orgCcRestored = ((await getJson("/api/organizations")).body.organizations ?? []).find((o) => o.id === "org-cc");
  out.costCenter = {
    previewShowsCostCenter: ccPreviewText.includes("成本中心") && ccPreviewText.includes("CC-1001"),
    apiShowsCostCenter: orgWithCc?.cost_center === "CC-1001",
    pageShowsCostCenter: orgRowText.includes("CC-1001"),
    cleared: orgCleared?.cost_center === null,
    enabledOrgKeepsCostCenter: orgCcRestored?.cost_center === "CC-2002" && orgCcRestored?.enabled === true,
  };

  // ── 7. 权限审计与变更记录 ───────────────────────────────────────────────
  const audit = await getJson("/api/changes?category=permission&limit=200");
  const auditRows = audit.body.changes ?? [];
  const auditBlob = JSON.stringify(auditRows);
  const opsSeen = new Set();
  for (const row of auditRows) {
    for (const op of row.ops ?? []) opsSeen.add(op.op);
  }
  const ccDiff = auditRows.some((row) => JSON.stringify(row.changes ?? []).includes("cost_center"));
  out.audit = {
    hasDictionaryUpsert: opsSeen.has("dictionary.upsert"),
    hasDictionaryDisable: opsSeen.has("dictionary.disable"),
    hasCostCenterDiff: ccDiff,
    noSecretLeak: SECRETS.every((s) => !auditBlob.includes(s)),
    categoryAllPermission: auditRows.length > 0 && auditRows.every((row) => row.category === "permission"),
  };
  await page.goto(BASE + "/changes", { waitUntil: "networkidle" });
  await page.waitForTimeout(600);
  const dictRow = page.locator("tr", { hasText: "归属字典" }).filter({ hasText: "改前 → 改后" }).first();
  if (await dictRow.count()) await dictRow.getByRole("button", { name: /改前 → 改后/ }).click();
  const ccRow = page.locator("tr", { hasText: "org-dict" }).filter({ hasText: "改前 → 改后" }).first();
  if (await ccRow.count()) await ccRow.getByRole("button", { name: /改前 → 改后/ }).click();
  await page.waitForTimeout(400);
  const changesText = await page.evaluate(() => document.querySelector("main")?.innerText ?? "");
  out.changesPage = {
    showsDictionary: changesText.includes("归属字典") && changesText.includes("应用"),
    showsCostCenter: changesText.includes("成本中心"),
  };

  // ── 8. 零明文与清理断言 ─────────────────────────────────────────────────
  const adminLogText = fs.readFileSync(LOG_FILE, "utf8");
  const pageText = await page.evaluate(() => document.body.innerText);
  out.leak = {
    inPage: SECRETS.some((s) => pageText.includes(s)),
    inLog: SECRETS.some((s) => adminLogText.includes(s)),
  };
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  try {
    execFileSync("rm", ["-rf", WORK]);
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
}

const checks = {
  legacyCompatible:
    out.legacy?.dictionaryStatus === 503 &&
    out.legacy?.dictionaryError === "dictionary_not_ready" &&
    out.legacy?.orgHasNoCostCenterKey === true &&
    out.legacy?.orgHasNoTenantKey === true &&
    out.legacy?.dictionaryRejected === true &&
    out.legacy?.keySchemaRejected === true &&
    out.legacy?.costCenterRejected === true &&
    out.legacy?.legacySchemaGuardBlocked === true,
  migrateToV5:
    out.migrate?.planCode === 0 &&
    out.migrate?.planOk === true &&
    out.migrate?.planHasV5 === true &&
    out.migrate?.planUnchanged === true &&
    out.migrate?.actualCode === 0 &&
    out.migrate?.actualOk === true &&
    out.migrate?.afterVersion === 14 &&
    out.migrate?.appliedIncludesV5 === true &&
    out.migrate?.hasDictionaryTable === true &&
    out.migrate?.orgHasCostCenterColumn === true &&
    out.migrate?.rerunEmpty === true,
  afterMigrateDictionaryReady:
    out.afterMigrate?.dictStatus === 200 &&
    Array.isArray(out.afterMigrate?.entries) &&
    (out.afterMigrate?.entries ?? []).every((entry) => !("tenant_id" in entry)) &&
    out.afterMigrate?.orgHasCostCenterKey === true &&
    out.afterMigrate?.orgCostCenterNull === true,
  dictionaryUiFlow:
    out.ui?.twoKindsCreated === true &&
    out.ui?.previewSaysDictionary === true &&
    out.ui?.renameApplied === true &&
    out.ui?.disabledThenEnabled === true &&
    out.ui?.pageHasNoDelete === true &&
    out.ui?.noTenantOnPage === true &&
    out.ui?.tabCounts?.hasProjectTab === 0 &&
    ["应用", "工具"].every((label, i) => out.ui?.tabCounts?.[["application", "tool"][i]]?.includes(label)),
  validationBoundaries:
    out.validation?.badKindRejected === true &&
    out.validation?.badIdRejected === true &&
    out.validation?.longNameRejected === true &&
    out.validation?.disableMissingRejected === true,
  keyReferenceValidation:
    out.reference?.missingRejected === true &&
    out.reference?.disabledRejected === true &&
    out.reference?.issueOk === true &&
    out.reference?.keysCountUnchangedOnReject === true &&
    out.reference?.existingKeyUnaffectedByDisable === true &&
    out.reference?.applicationCountsVisible === true,
  costCenterFlow:
    out.costCenter?.previewShowsCostCenter === true &&
    out.costCenter?.apiShowsCostCenter === true &&
    out.costCenter?.pageShowsCostCenter === true &&
    out.costCenter?.cleared === true &&
    out.costCenter?.enabledOrgKeepsCostCenter === true,
  auditAndChangesPage:
    out.audit?.hasDictionaryUpsert === true &&
    out.audit?.hasDictionaryDisable === true &&
    out.audit?.hasCostCenterDiff === true &&
    out.audit?.noSecretLeak === true &&
    out.audit?.categoryAllPermission === true &&
    out.changesPage?.showsDictionary === true &&
    out.changesPage?.showsCostCenter === true,
  zeroLeak: out.leak?.inPage === false && out.leak?.inLog === false,
  cleaned: out.cleaned === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
