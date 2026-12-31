// M2.1 的回归：接入方模板目录、选模板两步新建（含取消不落库）、换钥只显掩码与指纹、
// 缺钥接入方红标且不进选路表、admin import-credentials 不打印明文。
// 全部走真实链路：界面或接口产出变更文档 → 管理面 → 网关二进制落库 → 回读网关快照与选路表。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-providers.mjs
// 脚本输出里不打印任何明文密钥，只打印掩码、指纹与出现次数。
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-m25");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const REGISTRY = path.join(LOCAL, "db", "gw-reg.db");
const ADMIN_LOG = path.join(LOCAL, "run", "admin.log");
const GATEWAY_LOG = path.join(LOCAL, "run", "gateway.log");
const env = fs.readFileSync(ENV_FILE, "utf8");
const pick = (name) =>
  (new RegExp("^export " + name + "=(.*)$", "m").exec(env) || [])[1]?.trim().replace(/^['"]|['"]$/g, "") ?? "";
const KEK = pick("AGW_KEK");
const BIN = pick("GATEWAY_BIN");

const { adminBase: BASE } = validateBaseEnv();
const MODEL = "deepseek-v4-pro";
const NEW_PID = "pv-e2e-wizard"; // 两步新建走完的接入方
const CANCEL_PID = "pv-e2e-cancel"; // 取消后不该存在的接入方
const NOKEY_PID = "pv-e2e-nokey"; // 缺密钥的接入方
const NOKEY_EP = "ds-e2e-nokey"; // 它名下那条线路（应被跳过、不进选路表）
const IMPORT_PID = "pv-e2e-import"; // 只给 import-credentials 用的行
const IMPORT_REF = "PROVIDERS_E2E_ENVKEY";
const FIXTURES = [NEW_PID, CANCEL_PID, NOKEY_PID, IMPORT_PID];
// 明文只活在这个进程里：进界面、进库、进日志都算失败
const SECRET = "sk-e2e-" + crypto.randomBytes(12).toString("hex");
const SECRET2 = "sk-e2e-rot-" + crypto.randomBytes(12).toString("hex");
const secrets = [SECRET, SECRET2];

const sql = (statement) => execFileSync("sqlite3", [REGISTRY, statement]).toString().trim();
const quoted = (ids) => ids.map((id) => "'" + id + "'").join(",");
const sizeOf = (file) => (fs.existsSync(file) ? fs.statSync(file).size : 0);
const since = (file, start) => (fs.existsSync(file) ? fs.readFileSync(file).subarray(start).toString("utf8") : "");
const hashOf = (file) => crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");

const cleanFixtures = () => {
  sql("DELETE FROM endpoints WHERE provider_id IN (" + quoted(FIXTURES) + ");" + "DELETE FROM providers WHERE id IN (" + quoted(FIXTURES) + ");");
};
cleanFixtures();

const browser = await chromium.launch({ channel: "chrome" });
const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
const out = {};
const logStart = { admin: sizeOf(ADMIN_LOG), gateway: sizeOf(GATEWAY_LOG) };
process.on("exit", cleanFixtures);

// 向导是抽屉、确认卡是对话框，两者都带 role="dialog"：取最后出现的那个才是当前这一步
const dialogText = () =>
  page.evaluate(() => {
    const list = document.querySelectorAll('[role="dialog"]');
    const el = list[list.length - 1];
    return el ? el.innerText.replace(/\n+/g, " | ") : null;
  });
const getJson = (url) => page.evaluate((u) => fetch(u).then((r) => r.json()), url);
const providerRow = () => sql("SELECT id, name, type, credential_mode, credential_fingerprint, credential_hint FROM providers WHERE id='" + NEW_PID + "';");
const endpointIds = (pid) =>
  sql("SELECT id FROM endpoints WHERE provider_id='" + pid + "' ORDER BY priority DESC;").split("\n").map((line) => line.trim()).filter(Boolean);
const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);

// 登录：会话已在时跳过（常驻环境通常已登录）
async function login() {
  await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1500 });
  await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
}
const reloadGateway = () => postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
// 走真实写路径：/api/change/plan → /api/change/apply（落库永远是网关二进制）
const applyOps = (ops, reason) =>
  page.evaluate(
    async ({ ops, reason, password }) => {
      const post = (url, body, headers = {}) =>
        fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) }).then(async (r) => ({
          status: r.status,
          body: await r.json().catch(() => ({})),
        }));
      const plan = await post("/api/change/plan", { ops, reason });
      if (!plan.body.change_token) return { ok: false, status: plan.status, errors: plan.body.report?.errors ?? plan.body.detail };
      let proof = "";
      if (plan.body.reauth?.required) {
        const reauthed = await post("/api/auth/reauth", { password, change_token: plan.body.change_token });
        if (reauthed.status !== 200) return { ok: false, status: reauthed.status, errors: reauthed.body.error };
        proof = reauthed.body.reauth_token;
      }
      const applied = await post("/api/change/apply", { change_token: plan.body.change_token }, proof ? { "X-Reauth-Token": proof } : {});
      return { ok: applied.body.exit_code === 0, report: applied.body.report, reload: applied.body.reload };
    },
    { ops, reason, password: TEST_PASSWORD }
  );
const confirmInDialog = async (label) => {
  await page.getByText("确认并应用").waitFor({ timeout: 20000 });
  await page.waitForTimeout(300);
  // 计划返回前确认卡先渲染禁用按钮且不渲染二次验证框：等计划就绪（按钮可点或二次验证框出现）再读三项并填密码
  await page.waitForFunction(
    () => {
      const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
      return found && (!found.disabled || Boolean(document.querySelector("#action-confirm-password")));
    },
    null,
    { timeout: 20000 }
  );
  const text = await dialogText();
  // M9.4：含换密钥等敏感操作的分段要输当前密码二次验证
  const reauth = page.locator("#action-confirm-password");
  if (await reauth.count()) await reauth.fill(TEST_PASSWORD);
  await page.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText(/已落库/).waitFor({ timeout: 30000 });
  await page.waitForTimeout(500);
  const done = await dialogText();
  await page.getByRole("button", { name: label }).first().click();
  await page.waitForTimeout(800);
  return { plan: text, done };
};
const openWizard = async () => {
  await page.locator("button").filter({ hasText: "新增接入方" }).first().click();
  await page.getByText("第一步").first().waitFor({ timeout: 15000 });
};
const pickDeepSeek = async () => {
  await page.locator("button").filter({ hasText: "DeepSeek" }).first().click();
  await page.getByText("要开通的模型").first().waitFor({ timeout: 15000 });
};

await login();
await reloadGateway();

// ── 1. 模板目录：只读接口给出模板与默认线路 ──
const presets = await getJson("/api/presets");
out.presets = {
  status: presets.presets ? presets.presets.length : 0,
  ids: (presets.presets ?? []).map((p) => p.preset_id).slice(0, 4),
};
const deepseek = (presets.presets ?? []).find((p) => p.preset_id === "deepseek");
out.presetsShape = {
  hasDeepSeek: !!deepseek,
  protocols: deepseek?.protocols ?? [],
  models: (deepseek?.default_models ?? []).length,
  hasBaseUrls: Object.keys(deepseek?.base_urls ?? {}).length,
  // 模板里只有地址与提示，不该出现任何凭证字段
  noCredentialFields: !/credential_ciphertext|credential_hint|credential_fingerprint|"secret"/.test(JSON.stringify(presets)),
};

// ── 2. 选模板两步新建：第一段建接入方，第二段落密钥与线路 ──
// 模型列表接口在浏览器侧拦下来：回归不打外部网络，DeepSeek 模板按约定返回这两个模型
await page.route("**/api/provider-models", (route) =>
  route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({ models: [{ id: "deepseek-flash", name: "" }, { id: "deepseek-v4-pro", name: "" }] }),
  }),
);
await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
await openWizard();
const templateCards = await page.locator('[data-testid="wizard-template-panel-official"] [data-preset-id]').count();
const tabLabels = (await page.locator('[data-testid="wizard-template-tabs"] [role="tab"]').allInnerTexts()).map((text) => text.replace(/\s+/g, " ").trim());
const presetIdsIn = (panel) =>
  page.locator('[data-testid="wizard-template-panel-' + panel + '"] [data-preset-id]').evaluateAll((els) => els.map((el) => el.getAttribute("data-preset-id")));
const officialPresets = await presetIdsIn("official");
await page.locator('[data-testid="wizard-template-tab-cloud"]').click();
await page.locator('[data-testid="wizard-template-panel-cloud"]').waitFor({ timeout: 5000 });
const cloudPresets = await presetIdsIn("cloud");
await page.locator('[data-testid="wizard-template-tab-aggregator"]').click();
await page.locator('[data-testid="wizard-template-panel-aggregator"]').waitFor({ timeout: 5000 });
const aggregatorPresets = await presetIdsIn("aggregator");
const extrasPresets = await page.locator('[data-testid="wizard-template-extras"] [data-preset-id]').evaluateAll((els) => els.map((el) => el.getAttribute("data-preset-id")));
await page.locator('[data-testid="wizard-template-tab-official"]').click();
await page.locator('[data-testid="wizard-template-panel-official"]').waitFor({ timeout: 5000 });
out.wizardTabs = {
  threeTabs: tabLabels.length === 3 && tabLabels[0].startsWith("官方") && tabLabels[1].startsWith("云厂商") && tabLabels[2].startsWith("聚合网关"),
  official: officialPresets.includes("deepseek") && officialPresets.includes("zhipu-coding") && officialPresets.includes("kimi-coding") && officialPresets.includes("minimax-coding"),
  cloud: same(cloudPresets, ["dashscope", "volcengine"]),
  aggregator: same(aggregatorPresets, ["siliconflow", "openrouter"]),
  customInExtras: extrasPresets.includes("custom") && !officialPresets.includes("custom"),
  officialCardVisible: (await page.locator('[data-testid="wizard-template-panel-official"] [data-preset-id="deepseek"]').count()) === 1,
};
// Code Plan 模板：新建接入方时可以直接填订阅档位、周期、日期与自动续费
await page.locator('[data-testid="wizard-template-panel-official"] [data-preset-id="kimi-coding"]').click();
await page.locator('[data-testid="wizard-new-subscription"]').waitFor({ timeout: 15000 });
await page.locator("#nw-sub-plan").click();
await page.getByRole("option").first().waitFor({ timeout: 5000 });
const planOptionCount = await page.getByRole("option").count();
await page.keyboard.press("Escape");
await page.locator("#nw-sub-term").click();
await page.getByRole("option").first().waitFor({ timeout: 5000 });
const termOptionCount = await page.getByRole("option").count();
await page.keyboard.press("Escape");
await page.locator("#nw-sub-start").click();
await page.locator('[role="combobox"][aria-label="年份"]').waitFor({ timeout: 5000 });
const targetYear = new Date().getFullYear() + 1;
await page.locator('[role="combobox"][aria-label="年份"]').click();
await page.getByRole("option", { name: `${targetYear}年`, exact: true }).click();
await page.locator('[role="combobox"][aria-label="月份"]').click();
await page.getByRole("option", { name: "1月", exact: true }).click();
const quickMonth = await page.locator("[data-month]").getAttribute("data-month");
out.wizardInlineSubscription = {
  hasPlan: planOptionCount >= 4,
  hasTerm: termOptionCount >= 2,
  hasStartDate: (await page.locator("#nw-sub-start").count()) === 1,
  hasAccountRef: (await page.locator("#nw-sub-account").count()) === 1,
  autoRenewDefaultOn: await page.locator("#nw-sub-auto-renew").isChecked(),
  quickYearMonth: quickMonth === `${targetYear}-01`,
};
await page.keyboard.press("Escape");
await page.getByRole("button", { name: "换个模板" }).click();
await page.locator('[data-testid="wizard-template-panel-official"]').waitFor({ timeout: 5000 });
await pickDeepSeek();
await page.locator("#nw-id").fill(NEW_PID);
await page.locator("#nw-name").fill("接入方回归用例");
await page.getByPlaceholder("粘贴接入方给的 API key（必填）").fill(SECRET);
// 协议只作为说明展示，不再逐个勾选
const protocolNoteShown = (await page.locator('p:has-text("选中的每个模型都会按以上协议")').count()) === 1;
// 拉模型列表：接口返回的两个模型都在，模板推荐的默认勾上
await page.locator('[data-action="fetch-models"]').click();
await page.waitForSelector("[data-model-id]", { timeout: 15000 });
const modelCount = await page.locator("[data-model-id]").count();
const selectedModels = await page.evaluate(() =>
  [...document.querySelectorAll("[data-model-id] input[type=checkbox]")]
    .filter((el) => el.checked)
    .map((el) => el.getAttribute("aria-label")),
);
await page.locator("button").filter({ hasText: "预览变更" }).last().click();
await page.getByText("确认并应用").waitFor({ timeout: 20000 });
// #431 起确认卡在计划返回前保持加载态且按钮先出现：等三项摘要渲染后再读第一段
await page.getByText("改了什么：").last().waitFor({ timeout: 20000 });
await page.waitForTimeout(300);
const firstPlan = await dialogText();
// 第一段只该有 provider.upsert，不该带密钥与线路
out.firstSegment = {
  // #235 共享确认卡三项摘要显示服务端 op 与目标编号，变更差异区保留中文操作名（新增 / 接入方 <编号>）
  mentionsUpsert:
    /改了什么：1 条——provider\.upsert\s/.test(firstPlan ?? "") &&
    new RegExp("新增(?:\\s*\\|\\s*|\\s+)接入方(?:\\s*\\|\\s*|\\s+)" + NEW_PID).test(firstPlan ?? ""),
  noSecretOp:
    !/换密钥/.test(firstPlan ?? "") && !/provider\.set_secret/.test(firstPlan ?? "") && !/endpoint\.upsert/.test(firstPlan ?? ""),
  snippet: (firstPlan ?? "").slice(0, 120),
};
await page.getByRole("button", { name: "确认并应用" }).click();
await page.getByText("第 2 段").first().waitFor({ timeout: 30000 });
// 标题先变、校验还没算完：等新段计划返回并渲染确认三项，再读这一段的 ops
await page.getByText("改了什么：").last().waitFor({ timeout: 30000 });
await page.getByRole("button", { name: "确认并应用" }).waitFor({ timeout: 30000 });
await page.waitForTimeout(400);
const secondPlan = await dialogText();
out.secondSegment = {
  title: /第 2 段/.test(secondPlan ?? ""),
  mentionsSecret:
    /provider\.set_secret/.test(secondPlan ?? "") &&
    new RegExp("换密钥(?:\\s*\\|\\s*|\\s+)" + NEW_PID).test(secondPlan ?? ""),
  mentionsEndpoint:
    /endpoint\.upsert/.test(secondPlan ?? "") &&
    new RegExp("接入点(?:\\s*\\|\\s*|\\s+)" + NEW_PID + "-").test(secondPlan ?? ""),
};
await confirmInDialog("完成");
const afterWizard = {
  row: providerRow(),
  endpoints: endpointIds(NEW_PID),
};
// 落库的线路必须与模板逐字段一致（上下文、输出上限、输入模态、思考档位都是模板带的）
const createdEndpoints = (await getJson("/api/endpoints")).endpoints.filter((endpoint) => endpoint.provider_id === NEW_PID);
const deepseekTemplate = (presets.presets ?? []).find((preset) => preset.preset_id === "deepseek");
const fieldMatches = (endpoint) => {
  const model = (deepseekTemplate?.default_models ?? []).find((item) => item.client === endpoint.model_name);
  if (!model) return false;
  const expectedBase = deepseekTemplate?.base_urls?.[endpoint.native_format];
  return (
    endpoint.base_url === expectedBase &&
    endpoint.context_window === model.context_window &&
    endpoint.max_output_tokens === model.max_output_tokens &&
    JSON.stringify(endpoint.input_modalities ?? []) === JSON.stringify(model.input_modalities ?? []) &&
    JSON.stringify(endpoint.effort_levels ?? []) === JSON.stringify(model.effort_levels ?? []) &&
    (endpoint.effort_default ?? null) === (model.effort_default ?? null)
  );
};
out.wizardApplied = {
  provider: afterWizard.row.split("|"),
  endpointCount: afterWizard.endpoints.length,
  allPrefixed: afterWizard.endpoints.every((id) => id.startsWith(NEW_PID + "-")),
  templateCards,
  protocolNoteShown,
  modelCount,
  selectedModels: selectedModels.join(","),
  matchesTemplate: createdEndpoints.length === afterWizard.endpoints.length && createdEndpoints.every(fieldMatches),
  // 留个证据：没对上的那条线路差在哪个字段
  mismatched: createdEndpoints.filter((endpoint) => !fieldMatches(endpoint)).map((endpoint) => endpoint.id),
  sample: createdEndpoints.slice(0, 1).map((endpoint) => ({
    id: endpoint.id,
    context_window: endpoint.context_window,
    max_output_tokens: endpoint.max_output_tokens,
    input_modalities: endpoint.input_modalities,
    effort_levels: endpoint.effort_levels,
    effort_default: endpoint.effort_default,
  })),
};

// ── 3. 取消不落库：预览出来了，点取消就该什么都没写 ──
await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
await openWizard();
await pickDeepSeek();
await page.locator("#nw-id").fill(CANCEL_PID);
await page.locator("#nw-name").fill("取消用例");
await page.getByPlaceholder("粘贴接入方给的 API key（必填）").fill(SECRET);
await page.locator("button").filter({ hasText: "预览变更" }).last().click();
await page.getByText("确认并应用").waitFor({ timeout: 20000 });
await page.getByRole("button", { name: "取消" }).last().click();
await page.waitForTimeout(800);
out.cancelWritesNothing = {
  providerAbsent: sql("SELECT count(*) FROM providers WHERE id='" + CANCEL_PID + "';") === "0",
  endpointsAbsent: sql("SELECT count(*) FROM endpoints WHERE provider_id='" + CANCEL_PID + "';") === "0",
};

// ── 4. 换钥：只显掩码与指纹，明文不落界面、接口、库、日志 ──
await page.goto(BASE + "/providers/" + NEW_PID, { waitUntil: "networkidle" });
await page.locator("button").filter({ hasText: "换密钥" }).first().click();
await page.waitForTimeout(500);
await page.locator("#sk-secret").fill(SECRET2);
await page.locator("#sk-again").fill(SECRET2);
await page.locator("button").filter({ hasText: "预览变更" }).last().click();
await confirmInDialog("完成");
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(1000);

const rowAfterRotate = providerRow().split("|");
const ciphertext = sql("SELECT ifnull(credential_ciphertext,'') FROM providers WHERE id='" + NEW_PID + "';");
const providersJson = JSON.stringify(await getJson("/api/providers"));
const pageText = await page.locator("body").innerText();
const dbBytes = fs.readFileSync(REGISTRY);
out.rotate = {
  stored: rowAfterRotate[3] === "stored",
  fingerprint: rowAfterRotate[4],
  hint: rowAfterRotate[5],
  hintIsMasked: /…/.test(rowAfterRotate[5] ?? ""),
  pageShowsHint: pageText.includes(rowAfterRotate[5] ?? "\u0000"),
  pageShowsFingerprint: pageText.includes(rowAfterRotate[4] ?? "\u0000"),
  pageHasNoPlaintext: secrets.every((s) => !pageText.includes(s)),
  apiHasNoPlaintext: secrets.every((s) => !providersJson.includes(s)),
  apiHasNoCiphertextField: !providersJson.includes("credential_ciphertext"),
  dbHasNoPlaintext: secrets.every((s) => !dbBytes.includes(Buffer.from(s))),
  ciphertextNotPlaintext: ciphertext.length > 0 && !ciphertext.includes(SECRET2) && !ciphertext.includes(SECRET),
  adminLogHasNoPlaintext: secrets.every((s) => !since(ADMIN_LOG, logStart.admin).includes(s)),
  gatewayLogHasNoPlaintext: secrets.every((s) => !since(GATEWAY_LOG, logStart.gateway).includes(s)),
};

// ── 4b. 详情页「添加线路」：抽屉打开时接入方已经预选好这家 ──
await page.locator("button").filter({ hasText: "添加线路" }).first().click();
await page.waitForTimeout(600);
const addLineText = await page.evaluate(() => {
  const list = document.querySelectorAll('[role="dialog"]');
  const el = list[list.length - 1];
  return el ? el.innerText.replace(/\n+/g, " | ") : "";
});
out.addLine = {
  sheetOpen: /新增接入点/.test(addLineText),
  providerPreselected: addLineText.includes("接入方回归用例"),
};
await page.getByRole("button", { name: "取消" }).first().click();
await page.waitForTimeout(400);

// ── 4c. M2.5 已有接入方同步上游模型清单：检测差异 → 勾选 → 预览确认 → 应用 ──
// 上游模型列表在浏览器侧拦下来（不打外部网络），管理面返回真实差异结构；落库仍走真实 /api/change 链路。
const syncModel = "deepseek-v4-mini";
const syncShort = { anthropic_messages: "anthropic", openai_chat: "chat", openai_responses: "responses" };
const syncProtocols = deepseekTemplate?.protocols ?? [];
const flashEndpointIds = sql(
  "SELECT id FROM endpoints WHERE provider_id='" + NEW_PID + "' AND model_name='deepseek-flash' ORDER BY id;"
)
  .split("\n")
  .map((line) => line.trim())
  .filter(Boolean);
const syncOps = syncProtocols.map((protocol, index) => ({
  op: "endpoint.upsert",
  id: (NEW_PID + "-" + syncModel + "-" + (syncShort[protocol] ?? "line")).slice(0, 64),
  provider_id: NEW_PID,
  model_name: syncModel,
  native_format: protocol,
  upstream_model: syncModel,
  base_url: deepseekTemplate?.base_urls?.[protocol] ?? "",
  model_kind: "chat",
  priority: 100 - index,
  enabled: true,
}));
const syncPayload = {
  ok: true,
  provider_id: NEW_PID,
  preset_id: "deepseek",
  preset_name: "DeepSeek",
  protocols: syncProtocols,
  remote_count: 3,
  existing_count: 1,
  new_count: 2,
  local_only_count: 1,
  remote_models: [
    { id: "deepseek-v4-pro", name: "" },
    { id: syncModel, name: "Mini" },
    { id: "DeepSeek-V4-Pro", name: "" },
  ],
  existing_models: [{ id: "deepseek-v4-pro", name: "", endpoint_ids: endpointIds(NEW_PID).filter((id) => id.includes("deepseek-v4-pro")) }],
  new_models: [
    {
      id: syncModel,
      name: "Mini",
      client: syncModel,
      upstream: syncModel,
      selectable: true,
      lines: syncOps.map((op) => ({
        endpoint_id: op.id,
        native_format: op.native_format,
        base_url: op.base_url,
        conflict: false,
        conflict_reason: null,
        op,
      })),
    },
    {
      id: "DeepSeek-V4-Pro",
      name: "",
      client: "DeepSeek-V4-Pro",
      upstream: "DeepSeek-V4-Pro",
      selectable: false,
      lines: [
        {
          endpoint_id: NEW_PID + "-deepseek-v4-pro-anthropic",
          native_format: "anthropic_messages",
          base_url: deepseekTemplate?.base_urls?.anthropic_messages ?? "",
          conflict: true,
          conflict_reason: "endpoint_id_exists",
        },
      ],
    },
  ],
  local_only_models: [{ model_name: "deepseek-flash", upstream_model: "deepseek-flash", endpoint_ids: flashEndpointIds }],
  sampled_at: "2026-12-22T00:00:00Z",
};
await page.route("**/api/providers/" + NEW_PID + "/model-sync", (route) =>
  route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(syncPayload) }),
);
await page.goto(BASE + "/providers/" + NEW_PID, { waitUntil: "networkidle" });
await page.setViewportSize({ width: 1280, height: 800 });
// 窄屏下右侧对话面板默认是打开的全屏抽屉，等它渲染出来后关掉再操作详情页
await page.waitForTimeout(500);
const sheetClose = page.locator('[data-slot="sheet-close"]');
for (let i = 0; i < 20 && (await sheetClose.count()) === 0; i += 1) await page.waitForTimeout(100);
if (await sheetClose.count()) {
  await sheetClose.first().click();
  await page.waitForTimeout(400);
}
await page.locator('[data-testid="provider-model-sync"]').click();
const syncDialog = page.locator('[data-testid="provider-model-sync-dialog"]');
await syncDialog.waitFor({ timeout: 15000 });
await syncDialog.getByText(syncModel).first().waitFor({ timeout: 15000 });
const syncDialogText = await syncDialog.innerText();
const syncSummaryTiles = await syncDialog.locator('[data-testid="model-sync-summary"] > div').allInnerTexts();
const syncState = await page.evaluate((modelId) => {
  const dialog = document.querySelector('[data-testid="provider-model-sync-dialog"]');
  const checkbox = (id) =>
    dialog?.querySelector('[data-model-id="' + id + '"] input[type=checkbox]');
  const rect = dialog?.getBoundingClientRect();
  return {
    checked: Boolean(checkbox(modelId)?.checked),
    blockedDisabled: Boolean(checkbox("DeepSeek-V4-Pro")?.disabled),
    overflow: document.documentElement.scrollWidth <= window.innerWidth + 1,
    dialogFits: Boolean(rect && rect.left >= -1 && rect.right <= window.innerWidth + 1),
  };
}, syncModel);
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m25-model-sync-1280.png") });
await syncDialog.getByRole("button", { name: "预览新增线路" }).click();
const syncPlan = await confirmInDialog("完成");
await page.setViewportSize({ width: 1440, height: 900 });
const syncAfterEndpoints = (await getJson("/api/endpoints")).endpoints.filter((endpoint) => endpoint.provider_id === NEW_PID);
const createdSync = syncAfterEndpoints.filter((endpoint) => endpoint.model_name === syncModel);
const flashAfter = syncAfterEndpoints.filter((endpoint) => endpoint.model_name === "deepseek-flash");
const blockedCreated = syncAfterEndpoints.filter((endpoint) => endpoint.model_name === "DeepSeek-V4-Pro");
out.modelSync = {
  dialogOpened: true,
  summaryCounts:
    syncSummaryTiles.length === 4 &&
    syncSummaryTiles[0].includes("3") &&
    syncSummaryTiles[1].includes("1") &&
    syncSummaryTiles[2].includes("2") &&
    syncSummaryTiles[3].includes("1"),
  newModelChecked: syncState.checked,
  conflictBlocked: syncState.blockedDisabled && syncDialogText.includes("生成的线路编号已存在"),
  localOnlyShown: syncDialogText.includes("仅本地有") && syncDialogText.includes("deepseek-flash"),
  noOverflow1280: syncState.overflow && syncState.dialogFits,
  planMentionsTitle: /3 条线路/.test(syncPlan.plan ?? ""),
  createdCount: createdSync.length,
  createdMatchTemplate:
    createdSync.length === syncProtocols.length &&
    createdSync.every((endpoint) => {
      const protocol = endpoint.native_format;
      return (
        endpoint.upstream_model === syncModel &&
        endpoint.base_url === deepseekTemplate?.base_urls?.[protocol] &&
        endpoint.priority === 100 - syncProtocols.indexOf(protocol)
      );
    }),
  localOnlyUntouched: flashAfter.length === flashEndpointIds.length,
  blockedNotCreated: blockedCreated.length === 0,
};
await page.unroute("**/api/providers/" + NEW_PID + "/model-sync");

// ── 5. 缺密钥：网关跳过并记诊断，页面红标，选路表里没有它 ──
// 网关按「改动前状态」校验同一份文档里的每一条，所以「建接入方」与「给它加线路」必须分两份文档
// （设计文档决策第 13 条，界面上的两步确认也是这个原因）。
const noKeyProvider = await applyOps(
  [{ op: "provider.upsert", id: NOKEY_PID, name: "缺密钥用例", credential_ref: "PROVIDERS_E2E_MISSING_KEY", enabled: true, type: "custom" }],
  "接入方回归：建一个缺密钥的接入方"
);
const noKeySet = await applyOps(
  [
    {
      op: "endpoint.upsert",
      id: NOKEY_EP,
      provider_id: NOKEY_PID,
      model_name: MODEL,
      native_format: "anthropic_messages",
      upstream_model: MODEL,
      base_url: "https://api.deepseek.com",
      model_kind: "chat",
      priority: 3,
      enabled: true,
    },
  ],
  "接入方回归：给它加一条线路"
);
await reloadGateway();
await page.waitForTimeout(800);
const snapshot = await getJson("/api/gateway/status");
const routes = await getJson("/api/gateway/routes?model=" + encodeURIComponent(MODEL));
const routeIds = (routes.groups ?? []).flatMap((g) => g.endpoints.map((e) => e.id));
await page.goto(BASE + "/providers", { waitUntil: "networkidle" });
await page.waitForTimeout(1200);
const card = page.locator("article").filter({ hasText: NOKEY_PID }).first();
const cardVisible = await card.isVisible();
const cardInfo = {
  visible: cardVisible,
  text: cardVisible ? (await card.innerText().catch(() => "")).slice(0, 200) : "",
  warnBorder: cardVisible ? /border-warn/.test((await card.getAttribute("class").catch(() => "")) ?? "") : false,
};
out.missingKey = {
  applyOk: noKeyProvider.ok && noKeySet.ok,
  reloadOk: noKeySet.reload?.ok === true,
  diagnosticNamesIt: (snapshot.diagnostics ?? []).some((line) => line.includes(NOKEY_EP) && /没设或为空/.test(line)),
  notInRoutes: !routeIds.includes(NOKEY_EP),
  othersStillRouted: routeIds.length > 0,
  cardSaysMissing: /缺密钥/.test(cardInfo.text),
  cardBorderWarn: cardInfo.warnBorder,
};

// ── 6. 一次性搬迁：import-credentials 报告与输出里都没有明文 ──
const work = createTempDir("m21-import-");
const copyDb = path.join(work, "reg.db");
fs.copyFileSync(REGISTRY, copyDb);
// 造一行「老行」：只有 credential_ref，没有密文
execFileSync("sqlite3", [
  copyDb,
  "INSERT OR REPLACE INTO providers (id, name, credential_ref, enabled, credential_mode) VALUES ('" +
    IMPORT_PID +
    "', '搬迁用例', '" +
    IMPORT_REF +
    "', 1, NULL);",
]);
const runImport = (dry) => {
  const args = [BIN, "admin", "import-credentials", "--registry", copyDb];
  if (dry) args.push("--dry-run");
  const proc = execFileSync(args[0], args.slice(1), {
    env: { ...process.env, AGW_KEK: KEK, [IMPORT_REF]: SECRET },
    encoding: "utf8",
  });
  return proc;
};
const beforeHash = hashOf(copyDb);
const dryOut = runImport(true);
const afterDryHash = hashOf(copyDb);
const dryParsed = JSON.parse(dryOut.trim());
const dryMode = execFileSync("sqlite3", [copyDb, "SELECT ifnull(credential_mode,'NULL') FROM providers WHERE id='" + IMPORT_PID + "';"]).toString().trim();
// 环境里若还留着种子的 DEEPSEEK_API_KEY，导入会连那行一起搬；所以按编号找我们这一行，不数总行数
const importedRow = (parsed) => (parsed.imported ?? []).find((row) => row.id === IMPORT_PID);
const realOut = runImport(false);
const realParsed = JSON.parse(realOut.trim());
const importedMode = execFileSync("sqlite3", [copyDb, "SELECT credential_mode FROM providers WHERE id='" + IMPORT_PID + "';"]).toString().trim();
const importedFp = execFileSync("sqlite3", [copyDb, "SELECT credential_fingerprint FROM providers WHERE id='" + IMPORT_PID + "';"]).toString().trim();
out.importCredentials = {
  dryRunUnchanged: beforeHash === afterDryHash && dryMode === "NULL",
  // 预览会报「会导入哪几行、指纹是什么」，但一个字节都不写
  dryRunReportsOnly: !!importedRow(dryParsed) && dryParsed.dry_run === true,
  realImported: !!importedRow(realParsed) && importedMode === "stored",
  fingerprintMatches: importedRow(realParsed)?.fingerprint === importedFp && importedFp.length === 12,
  outputHasNoPlaintext: secrets.every((s) => !dryOut.includes(s) && !realOut.includes(s)),
  outputMentionsHintOnly: /…/.test(realOut) || /hint/.test(realOut),
};
fs.rmSync(work, { recursive: true, force: true });

// ── 收尾：夹具清干净，网关照旧加载 ──
cleanFixtures();
const reloadAfter = await reloadGateway();
out.cleanup = {
  providersLeft: Number(sql("SELECT count(*) FROM providers WHERE id IN (" + quoted(FIXTURES) + ");")),
  endpointsLeft: Number(sql("SELECT count(*) FROM endpoints WHERE provider_id IN (" + quoted(FIXTURES) + ");")),
  reloadOk: reloadAfter.status === 200 && reloadAfter.json?.reloaded === true,
};

// ── 汇总 ──
const booleans = [];
const walk = (value) => {
  if (value && typeof value === "object") Object.values(value).forEach(walk);
  else if (typeof value === "boolean") booleans.push(value);
};
walk(out);
const failedKeys = [];
const walkNamed = (value, prefix) => {
  if (value && typeof value === "object") {
    for (const [k, v] of Object.entries(value)) walkNamed(v, prefix ? prefix + "." + k : k);
  } else if (value === false) failedKeys.push(prefix);
};
walkNamed(out, "");
out.ok = failedKeys.length === 0;
out.failed = failedKeys;
out.booleanTotal = booleans.length;

console.log(JSON.stringify(out, null, 2));
await browser.close();
process.exit(out.ok ? 0 : 1);
