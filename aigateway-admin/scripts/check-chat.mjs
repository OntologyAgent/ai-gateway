// M12.1 的回归：右侧面板真通道——流式文本、表格、图表、表单到预览确认、错误如实、密钥零暴露、
// 上游把工具调用写成 DSML 标记时要么代为执行、要么要求重发（标记不进面板）。
// 全部走真实链路：假模型（动态端口）← 管理面（动态端口）← 浏览器。
// 用法：node scripts/check-chat.mjs（不需要常驻环境；用完自己收）
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { ensureTestAccount, loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { getDateTime, setDateTime } from "./date-time-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { tempDir, nowAnchor, utcSeconds, DAY_MS } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-chat");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.join(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const env = fs.readFileSync(ENV_FILE, "utf8");
const pick = (name) =>
  (new RegExp("^export " + name + "=(.*)$", "m").exec(env) || [])[1]?.trim().replace(/^['"]|['"]$/g, "") ?? "";
const GATEWAY_ADMIN = pick("GATEWAY_ADMIN_TOKEN");
const BIN = pick("GATEWAY_BIN");

const PORT = await allocatePort();
const FAKE_PORT = await allocatePort();
const { gatewayBase: GATEWAY_URL } = validateBaseEnv();
const TEST_KEY = "chat-regress-" + crypto.randomBytes(8).toString("hex");
const WORK = createTempDir("m12-chat-");
const KEYS_DB = path.join(WORK, "keys.db");
const USAGE_DB = path.join(WORK, "usage.db");
const REGISTRY_DB = pick("GATEWAY_REGISTRY_SQLITE_PATH");
const ADMIN_LOG = path.join(WORK, "admin.log");
const ADMIN_DB = path.join(WORK, "admin.db");
process.env.ADMIN_DB = ADMIN_DB;
const BACKUP_DIR = path.join(WORK, "backups");
const ACCOUNT_LOGIN = "chat-reg-" + crypto.randomBytes(4).toString("hex");
const ACCOUNT_PASS = "ChatPass-" + crypto.randomBytes(6).toString("hex");
const ACCOUNT_NEW_PASS = "ChatReset-" + crypto.randomBytes(6).toString("hex");
const accountSecrets = [ACCOUNT_PASS, ACCOUNT_NEW_PASS, ACCOUNT_PASS + "-wrong"];
const inviteTokens = [];
let createdAccountId = "";
const planRequests = [];
const planResponses = [];
const directRequests = [];
let secretValue = "";

const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString();
// 回归环境可能把统计时区配成非 UTC（登记库 settings.usage.day_offset）；夹具日汇总与断言跟着它走。
const readOffsetMinutes = () => {
  try {
    const raw = sql(REGISTRY_DB, "SELECT value FROM settings WHERE key='usage.day_offset';").trim().toUpperCase();
    if (!raw || raw === "UTC") return 0;
    const m = /^([+-])(\d{2}):(\d{2})$/.exec(raw);
    if (!m) return 0;
    return (m[1] === "+" ? 1 : -1) * (Number(m[2]) * 60 + Number(m[3]));
  } catch {
    return 0;
  }
};
const tzOffsetMinutes = readOffsetMinutes();
const tzLabel =
  tzOffsetMinutes === 0
    ? "UTC"
    : "UTC" +
      (tzOffsetMinutes > 0 ? "+" : "-") +
      String(Math.floor(Math.abs(tzOffsetMinutes) / 60)).padStart(2, "0") +
      ":" +
      String(Math.abs(tzOffsetMinutes) % 60).padStart(2, "0");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// 相对当前时刻生成表单里的未来生效/到期时间与固定夹具时间，不硬编码绝对日期。
const ANCHOR = nowAnchor();
const FUTURE_AT = utcSeconds(ANCHOR + 30 * DAY_MS);
const PAST_FIXTURE_AT = utcSeconds(ANCHOR - 1 * DAY_MS);
const CUR_PERIOD = utcSeconds(ANCHOR).slice(0, 7);

const waitHttp = async (url) => {
  for (let i = 0; i < 80; i++) {
    if (await fetch(url).then((r) => r.status < 500).catch(() => false)) return true;
    await sleep(250);
  }
  return false;
};

const out = {};
const browser = await chromium.launch({ channel: "chrome" });
try {
  // 夹具：一把密钥 + 两条用量事件
  fs.writeFileSync(KEYS_DB, "");
  sql(KEYS_DB,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT);" +
    "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, login_name TEXT, display_name TEXT, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active');" +
    "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (user_id, organization_id));" +
    "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);" +
    "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (team_id, user_id));" +
    "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1);" +
    "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0);" +
    "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, key_prefix TEXT, expires_at TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0);" +
    "CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('application','tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));" +
    "INSERT INTO organizations (id,tenant_id,kind,enabled,name) VALUES ('org-chat','t1','internal',1,'对话回归组织');" +
    "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('subj-chat','t1','internal','subj-chat','对话回归用户',1,'active');" +
    "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('subj-chat','org-chat','org_member',1);" +
    "INSERT INTO teams (id, tenant_id, organization_id, name, enabled) VALUES ('team-chat','t1','org-chat','对话回归团队',1);" +
    "INSERT INTO team_memberships (team_id, user_id, role, enabled) VALUES ('team-chat','subj-chat','admin',1);" +
    "INSERT INTO projects (id, tenant_id, team_id, project_alias, name, enabled) VALUES ('proj-chat','t1','team-chat','proj-chat','对话回归项目',1);" +
    "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, user_id, organization_id, team_id, default_project_id, default_application_id, default_tool_id) VALUES ('vk-chat','t1','hash-not-used',1,'agw-t1-abcdef12','subj-chat','org-chat','team-chat','proj-chat','app-chat','tool-chat');" +
    "INSERT INTO dictionary_entries (kind,id,tenant_id,name,enabled) VALUES ('application','payment-gateway','t1','支付网关应用',1);" +
    "INSERT INTO dictionary_entries (kind,id,tenant_id,name,enabled) VALUES ('application','app-chat','t1','对话默认应用',1);" +
    "INSERT INTO dictionary_entries (kind,id,tenant_id,name,enabled) VALUES ('tool','tool-chat','t1','对话默认工具',1);");
  fs.writeFileSync(USAGE_DB, "");
  const chatToday = new Date(Date.now() + tzOffsetMinutes * 60000).toISOString().slice(0, 10);
  const chatLast = new Date(Date.now() - 3600e3).toISOString().slice(0, 19) + "Z";
  sql(USAGE_DB,
    "CREATE TABLE usage_events (request_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tenant_id TEXT NOT NULL, virtual_key_id TEXT, org_id TEXT, org_kind TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER, provider TEXT, project_id TEXT, project_source TEXT, application_id TEXT, application_source TEXT, tool_id TEXT, tool_source TEXT, subject_id TEXT, status_code INTEGER, cached_tokens INTEGER DEFAULT 0, usage_state TEXT, endpoint_id TEXT);" +
    "INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, org_id, org_kind, model, tokens_in, tokens_out, project_id, project_source, application_id, application_source) VALUES ('r1','" + new Date(Date.now() - 3600e3).toISOString().slice(0, 19) + "Z','t1','vk-chat','org-chat','internal','deepseek-flash',10,5,'proj-chat','key','app-chat','request');" +
    "INSERT INTO usage_events (request_id, ts, tenant_id, virtual_key_id, org_id, org_kind, model, tokens_in, tokens_out) VALUES ('r2','" + new Date(Date.now() - 7200e3).toISOString().slice(0, 19) + "Z','t1','vk-chat','org-chat','internal','deepseek-flash',7,3);" +
    "CREATE TABLE usage_daily (day TEXT NOT NULL, org_id TEXT NOT NULL, org_kind TEXT NOT NULL, project_id TEXT NOT NULL, application_id TEXT NOT NULL, virtual_key_id TEXT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL, endpoint_id TEXT NOT NULL, status_code INTEGER NOT NULL, calls INTEGER NOT NULL, failed INTEGER NOT NULL, rejected INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cached_tokens INTEGER NOT NULL, not_captured INTEGER NOT NULL, last_ts TEXT NOT NULL, PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code));" +
    "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);" +
    "INSERT INTO usage_meta VALUES ('day_offset_minutes','" + tzOffsetMinutes + "');" +
    "INSERT INTO usage_daily VALUES ('" + chatToday + "','org-chat','internal','','','vk-chat','deepseek-flash','','',200,2,0,0,17,8,0,0,'" + chatLast + "');");

  ensureTestAccount();
  sql(ADMIN_DB,
    "INSERT OR REPLACE INTO tracking_providers (provider_id, enabled, updated_by, updated_at) VALUES ('deepseek',0,'regress','" + PAST_FIXTURE_AT + "');" +
    // 跟踪运行重试表单会在确认后校验数据源存在：种一条自定义来源，避免重试因无来源 404；接入方显式关闭，运行不访问外网。
    "INSERT OR REPLACE INTO tracking_sources (provider_id, source_id, kind, url, label, extract_hint, enabled, origin, template_overridden, created_at, updated_at) VALUES ('deepseek','pricing','price','https://api.deepseek.com/pricing','DeepSeek 定价页','',1,'custom',1,'" + PAST_FIXTURE_AT + "','" + PAST_FIXTURE_AT + "');" +
    "INSERT INTO alert_events (ts, rule_id, kind, severity, title, status) VALUES ('" + PAST_FIXTURE_AT + "','quota-default','quota_threshold','warning','对话回归告警','open');");
  children.push(spawn(path.join(ROOT, ".venv", "bin", "python"), [path.join(ROOT, "scripts", "fake-llm.py"), String(FAKE_PORT)], {
    stdio: "ignore",
    env: { ...process.env, NO_PROXY: "127.0.0.1,localhost" },
  }));
  const log = fs.openSync(ADMIN_LOG, "w");
  children.push(spawn(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--host", "127.0.0.1", "--port", String(PORT)], {
    cwd: ROOT,
    stdio: ["ignore", log, log],
    env: {
      ...process.env,
      ADMIN_DB,
      ADMIN_MAIL_WORKER_DISABLED: "1",
      ONBOARDING_RETRY_WORKER_DISABLED: "1",
      GATEWAY_BASE_URL: GATEWAY_URL,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
      GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
      GATEWAY_BACKUP_DIRS: BACKUP_DIR,
      CHAT_LLM_BASE_URL: "http://127.0.0.1:" + FAKE_PORT,
      CHAT_LLM_API_KEY: TEST_KEY,
      CHAT_LLM_MODEL: "deepseek-flash",
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
    },
  }));
  out.planeUp = await waitHttp("http://127.0.0.1:" + PORT + "/api/health");
  // index.html 必须回源核对：不然重建后浏览器继续跑旧前端壳（面板看得到、点不动）。
  const indexHead = await fetch("http://127.0.0.1:" + PORT + "/").then((r) => ({ status: r.status, cache: r.headers.get("cache-control") }));
  out.indexHead = indexHead;

  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  page.on("request", (request) => {
    if (request.method() !== "POST") return;
    if (request.url().includes("/api/change/plan")) planRequests.push(request.postData() || "");
    try {
      directRequests.push(new URL(request.url()).pathname);
    } catch {
      // 非标准 URL 忽略
    }
  });
  page.on("response", async (response) => {
    if (response.request().method() === "POST" && response.url().includes("/api/change/plan")) {
      try {
        planResponses.push(await response.text());
      } catch {
        // 响应体拿不到就跳过，不拖垮整支脚本
      }
    }
  });
  await page.goto("http://127.0.0.1:" + PORT + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  await page.waitForTimeout(800);

  // 面板可见、显示模型名
  out.panel = {
    agent: await page.getByText("Agent", { exact: true }).count(),
    model: (await page.evaluate(() => document.body.innerText)).includes("deepseek-flash"),
    noPrototypeBadge: !(await page.evaluate(() => document.body.innerText)).includes("原型"),
  };

  const ask = async (text, waitFor) => {
    const input = page.getByPlaceholder(/描述要改什么|对话通道未配置/);
    await input.fill(text);
    await page.getByRole("button", { name: "发送" }).click();
    await waitFor();
  };

  const closeAnyDialog = async () => {
    try {
      const dialog = page.locator("[role=dialog]").last();
      if (!(await dialog.count())) return;
      const dismiss = dialog.getByRole("button", { name: /^(取消|关闭|完成)$/ }).last();
      if (await dismiss.count()) await dismiss.click({ timeout: 3000 }).catch(() => undefined);
      else await page.keyboard.press("Escape");
      await page.waitForTimeout(150);
    } catch {
      // 清理弹窗失败不覆盖原始错误
    }
  };

  // #235：独立写操作统一经共享确认卡（ActionConfirmDialog）先展示三项再确认；默认确认按钮文案为「确认」。
  const openConfirmDialog = async (titlePart) => {
    const dialog = page.locator("[role=dialog]").filter({ hasText: titlePart }).last();
    await dialog.getByText("改了什么：").waitFor({ timeout: 20000 });
    return dialog;
  };
  const confirmButton = (dialog) => dialog.getByRole("button", { name: "确认", exact: true });
  const finishDialog = async (dialog) => {
    const done = dialog.getByRole("button", { name: "完成", exact: true });
    await done.waitFor({ timeout: 20000 });
    await done.click();
    await page.waitForTimeout(150);
  };
  const closeResultDialog = async (dialog) => {
    try {
      const done = dialog.getByRole("button", { name: "完成", exact: true });
      await done.waitFor({ state: "visible", timeout: 5000 });
      await done.click();
      await page.waitForTimeout(150);
    } catch {
      await closeAnyDialog();
    }
  };

  // 1) 密钥表格
  await ask("有哪些密钥在用", async () => {
    await page.getByText("虚拟密钥", { exact: true }).first().waitFor({ timeout: 20000 });
  });
  const keysText = await page.evaluate(() => document.body.innerText);
  out.keysTable = {
    prefix: keysText.includes("agw-t1-abcdef12"),
    status: keysText.includes("启用中"),
    noHash: !keysText.includes("hash-not-used"),
    hasDefaultColumn: keysText.includes("默认归属"),
    showsDefaultProject: keysText.includes("proj-chat"),
    showsDefaultApplication: keysText.includes("app-chat"),
    showsDefaultTool: keysText.includes("tool-chat"),
  };
  // 工具轮次必须把思考内容带回上游：假模型照 DeepSeek 的规矩，缺了回 400。
  out.toolTurnNoBadRequest = !keysText.includes("模型返回了");

  // 2) 用量图表 + 明细
  const usageTitle = "今日（" + tzLabel + "）调用";
  await ask("最近用量怎么样", async () => {
    await page.getByText(usageTitle).first().waitFor({ timeout: 20000 });
  });
  out.usage = {
    chart: await page.getByText(usageTitle).count(),
    orgRow: (await page.evaluate(() => document.body.innerText)).includes("org-chat"),
    table: (await page.evaluate(() => document.body.innerText)).includes("调用数"),
  };

  // 3) 表单 → 预览确认（取消，不留痕迹）
  await ask("给 deepseek 加个备用接入点，出个表单", async () => {
    await page.locator("[data-testid=a2ui-form]").first().waitFor({ timeout: 20000 });
  });
  out.form = { shown: await page.locator("[data-testid=a2ui-form]").count(), hasFormAction: (await page.evaluate(() => document.body.innerText)).includes("出变更计划") };
  await page.locator("#a2ui-id").fill("ds-chat-backup");
  await page.locator("#a2ui-provider_id").fill("deepseek");
  await page.locator("#a2ui-model_name").fill("deepseek-v4-pro");
  await page.locator("#a2ui-native_format").fill("anthropic_messages");
  await page.locator("#a2ui-upstream_model").fill("deepseek-v4-pro");
  await page.locator("#a2ui-base_url").fill("https://api.deepseek.com/anthropic");
  await page.locator("#a2ui-priority").fill("40");
  await page.getByRole("button", { name: "出变更计划" }).click();
  await page.getByText("变更原因").first().waitFor({ timeout: 20000 });
  out.formOpensPlan = true;
  await page.getByRole("button", { name: "取消" }).first().click();
  await page.waitForTimeout(400);

  // 4) 失败如实
  await ask("这次会失败", async () => {
    await page.getByText(/模型服务出错了/).first().waitFor({ timeout: 20000 });
  });
  out.error = (await page.evaluate(() => document.body.innerText)).includes("稍后再试");

  // 5) 工具覆盖（M12.2）：读工具逐个调通；写工具逐类「出表单 → 出计划 → 取消」，库里零变化
  const composer = page.getByPlaceholder(/描述要改什么|对话通道未配置/);
  const askTool = async (name, args) => {
    await composer.fill("CALL " + name + " " + JSON.stringify(args));
    await page.getByRole("button", { name: "发送" }).click();
    await page.getByText("查了：" + name).last().waitFor({ timeout: 20000 });
  };

  const readCases = [
    ["gateway_status", {}],
    ["runtime_config", {}],
    ["schema_status", {}],
    ["list_organizations", {}],
    ["list_users", {}],
    ["list_teams", {}],
    ["list_projects", {}],
    ["list_agents", {}],
    ["list_dictionary", {}],
    ["list_prices", {}],
    ["list_price_rules", {}],
    ["list_official_price_drafts", { provider_id: "deepseek", model: "deepseek-flash" }],
    ["list_provider_fees", { fee_type: "byok_fee" }],
    ["list_credit_packs", { kind: "pack" }],
    ["list_billing_plans", { product_line: "glm_coding", holdings: true }],
    ["list_subscription_templates", { preset_id: "zhipu-coding" }],
    ["list_subscriptions", {}],
    ["list_subscription_costs", { period: CUR_PERIOD, view: "periods" }],
    ["list_change_proposals", { status: "pending" }],
    ["tracking_status", { latest: 2 }],
    ["list_tracking_sources", {}],
    ["list_tracking_runs", { limit: 5 }],
    ["list_provider_balances", {}],
    ["query_provider_balance", { provider_id: "no-such-provider" }],
    ["list_provider_balance_history", { provider_id: "deepseek" }],
    ["list_quotas", {}],
    ["list_model_groups", {}],
    ["list_alerts", { limit: 10 }],
    ["list_model_aliases", {}],
    ["list_endpoint_price_bindings", {}],
    ["usage_health", {}],
    ["list_providers", {}],
    ["list_endpoints", {}],
    ["routes_for_model", {}],
    ["list_keys", {}],
    ["usage_summary", { window_hours: 24, group_by: "org" }],
    ["usage_events", { limit: 5 }],
    ["usage_unpriced", { group_by: "model" }],
    ["list_changes", { limit: 5 }],
    ["list_circuits", {}],
    ["list_backups", { limit: 5 }],
    ["usage_timezone_status", {}],
    ["list_accounts", {}],
    ["list_permission_matrix", {}],
    ["list_auth_events", { limit: 5 }],
    ["probe_endpoint", { endpoint_id: "no-such-endpoint" }],
    ["provider_model_diff", { provider_id: "deepseek" }],
  ];
  out.readExpected = readCases.map(([name]) => name);
  out.readTools = {};
  for (const [name, args] of readCases) {
    try {
      await askTool(name, args);
      out.readTools[name] = true;
    } catch {
      out.readTools[name] = false;
    }
  }
  out.readToolErrors = await page.evaluate(() => document.body.innerText.includes("没有这个工具"));

  const ids = await page.evaluate(async () => {
    const [providers, endpoints] = await Promise.all([
      fetch("/api/providers").then((r) => r.json()),
      fetch("/api/endpoints").then((r) => r.json()),
    ]);
    return {
      provider: (providers.providers ?? [])[0]?.id ?? null,
      endpoint: (endpoints.endpoints ?? [])[0]?.id ?? null,
    };
  });
  const writeCases = [
    ["propose_org_upsert", { id: "org-chat" }],
    ["propose_org_disable", { id: "org-chat" }],
    ["propose_dictionary_upsert", { kind: "application", id: "payment-gateway" }],
    ["propose_dictionary_disable", { kind: "application", id: "payment-gateway" }],
    ["propose_price_publish", { id: "price-chat-demo", provider_id: "deepseek", model: "chat-pricing-demo-model", native_format: "anthropic_messages", currency: "USD", input_price_micros: "300000", output_price_micros: "1200000", cache_read_price_micros: "6000", effective_from: FUTURE_AT }],
    ["propose_price_rule_publish", { id: "rule-chat-demo", provider_id: "deepseek", model: "chat-pricing-demo-model", native_format: "anthropic_messages", currency: "USD", pricing_model_type: "rule_set", rule_json: '{"include_base_price": true}', effective_from: FUTURE_AT }],
    ["propose_provider_fee_publish", { id: "or-chat-fee", provider_id: "", name: "对话平台费", fee_type: "platform_fee", basis: "topup_amount", currency: "USD", charge_to: "on_top", condition_json: '{"payment_method": "card"}', effect_json: '{"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"}', effective_from: FUTURE_AT }],
    ["propose_credit_pack_publish", { id: "glm-chat-pack", provider_id: "", kind: "pack", name: "对话积分包", currency: "CNY", price_json: "{}", credits_json: '{"mode": "fixed", "credits": 10000}', validity_json: '{"months": 2}', limits_json: '{"max_purchases_per_month": 3}', eligibility_json: '{}', application_json: '{"exempt_overage": true}', refund_json: '{"refundable": true, "unused_only": true}', effective_from: FUTURE_AT }],
    ["propose_billing_plan_publish", { id: "glm-chat-plan", provider_id: "", product_line: "glm_coding", name: "对话订阅套餐", tier: "lite", currency: "CNY", price_json: '{"cycle": "month", "price_micros": 94000000}', quotas_json: '{"pools": [{"id": "5h", "credits": 2000, "window": "5h"}]}', credit_charge_json: '{"mode": "coefficient", "coefficient_cel": "1.0"}', rate_limits_json: '{"allowed_models": ["glm-5"]}', overage_json: '{"mode": "wait", "wait_for": "5h"}', eligibility_json: '{"key_isolation": "shared"}', effective_from: FUTURE_AT }],
    ["propose_key_create", { user_id: "subj-chat", organization_id: "org-chat" }],
    ["propose_key_revoke", { id: "vk-chat" }],
    ["propose_user_upsert", { id: "user-chat" }],
    ["propose_team_upsert", { id: "team-chat" }],
    ["propose_agent_upsert", { id: "agent-chat" }],
  ];
  if (ids.provider) {
    writeCases.push(["propose_provider_upsert", { id: ids.provider }]);
  }
  if (ids.endpoint) {
    writeCases.push(["propose_endpoint_upsert", { id: ids.endpoint }]);
  }
  const counts = () =>
    page.evaluate(async () => {
      const [orgs, keys] = await Promise.all([
        fetch("/api/organizations").then((r) => r.json()),
        fetch("/api/keys").then((r) => r.json()),
      ]);
      return {
        orgs: (orgs.organizations ?? []).length,
        keys: (keys.keys ?? []).length,
      };
    });

  out.writeExpected = writeCases.map(([name]) => name);
  const before = await counts();
  out.writeForms = {};
  out.confirmCards = {};
  out.keyCardSaysNotModels = null;
  for (const [name, args] of writeCases) {
    try {
      await askTool(name, args);
      const form = page.locator("[data-testid=a2ui-form]").last();
      await form.waitFor({ timeout: 20000 });
      if (name === "propose_provider_upsert") {
        // M2.1：接入方目录四列要出现在对话表单里（设计 5.3）
        const text = await form.innerText();
        out.providerFormFields = ["接入方类型", "官网", "去取密钥的地址", "排序"].filter((label) => text.includes(label));
      }
      await form.getByRole("button", { name: "出变更计划" }).click();
      const dialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
      await dialog.getByText("改了什么：").waitFor({ timeout: 20000 });
      const card = await dialog.innerText();
      out.confirmCards[name] = card;
      if (name === "propose_key_create") out.keyCardSaysNotModels = card.includes("不涉及");
      await dialog.getByRole("button", { name: "取消" }).click();
      await page.waitForTimeout(200);
      out.writeForms[name] = true;
    } catch {
      out.writeForms[name] = false;
    }
  }
  const after = await counts();
  out.writeCancel = { before, after, same: JSON.stringify(before) === JSON.stringify(after) };

  // 5a) WP5E-1：草案编号预填价格 / 规则表单（只出表单与计划，取消不落库）
  const sendCallAndWaitForm = async (name, args) => {
    const before = await page.locator("[data-testid=a2ui-form]").count();
    await composer.fill("CALL " + name + " " + JSON.stringify(args));
    await page.getByRole("button", { name: "发送" }).click();
    await page.waitForFunction((n) => document.querySelectorAll("[data-testid=a2ui-form]").length > n, before, { timeout: 20000 });
  };
  await sendCallAndWaitForm("propose_price_publish", { draft_id: "deepseek-deepseek-flash" });
  const draftPriceForm = page.locator("[data-testid=a2ui-form]").last();
  const priceEffectiveValue = await getDateTime(page, draftPriceForm.locator("#a2ui-effective_from"));
  out.officialDraftForm = {
    priceId: await draftPriceForm.locator("#a2ui-id").inputValue().catch(() => ""),
    priceModel: await draftPriceForm.locator("#a2ui-model").inputValue().catch(() => ""),
    priceInput: await draftPriceForm.locator("#a2ui-input_price_micros").inputValue().catch(() => ""),
    priceEffective: priceEffectiveValue,
    priceEffectiveIsNow:
      /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(priceEffectiveValue) &&
      Math.abs(Date.now() - Date.parse(priceEffectiveValue)) < 15 * 60 * 1000,
    priceEffectivePicker: (await draftPriceForm.locator("button#a2ui-effective_from[data-slot=date-time-picker]").count()) === 1,
  };
  await setDateTime(page, draftPriceForm.locator("#a2ui-effective_from"), FUTURE_AT);
  await draftPriceForm.getByRole("button", { name: "出变更计划" }).click();
  const draftPriceDialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
  await draftPriceDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
  try {
    const parsed = JSON.parse(planRequests[planRequests.length - 1] || "{}");
    out.officialDraftForm.pricePlanOp = parsed.ops?.[0]?.op ?? null;
  } catch {
    out.officialDraftForm.pricePlanOp = null;
  }
  await draftPriceDialog.getByRole("button", { name: "取消" }).click();
  await page.waitForTimeout(200);
  await sendCallAndWaitForm("propose_price_rule_publish", { draft_id: "deepseek-deepseek-flash" });
  const draftRuleForm = page.locator("[data-testid=a2ui-form]").last();
  out.officialDraftForm.ruleId = await draftRuleForm.locator("#a2ui-id").inputValue().catch(() => "");
  out.officialDraftForm.ruleBasePrice = await draftRuleForm.locator("#a2ui-base_price_id").inputValue().catch(() => "");
  out.officialDraftForm.ruleHasTextarea = (await draftRuleForm.locator("textarea#a2ui-rule_json").count()) === 1;
  out.officialDraftForm.ruleJson = await draftRuleForm.locator("textarea#a2ui-rule_json").inputValue().catch(() => "");

  // 5b) M12.9 / M12.10：配置类请求（不带 CALL）先出表单；新建接入方 id 留空出空表单，
  //     credential_ref 不再手填，提交时按编号自动生成。
  const formsBefore = await page.locator("[data-testid=a2ui-form]").count();
  await ask("帮我新建接入方", async () => {
    await page.waitForFunction((prev) => document.querySelectorAll("[data-testid=a2ui-form]").length > prev, formsBefore, { timeout: 20000 });
  });
  const newProviderForm = page.locator("[data-testid=a2ui-form]").last();
  await newProviderForm.waitFor({ timeout: 20000 });
  const newProviderText = await newProviderForm.innerText();
  out.providerNewForm = {
    autoForm: true,
    noCredentialRefField: (await newProviderForm.locator("#a2ui-credential_ref").count()) === 0 && !newProviderText.includes("凭证变量名"),
    hasCatalog: ["接入方类型", "官网", "去取密钥的地址", "排序"].every((label) => newProviderText.includes(label)),
  };
  const beforeNewPlan = planRequests.length;
  await newProviderForm.locator("#a2ui-id").fill("chat-new-provider");
  await newProviderForm.locator("#a2ui-name").fill("对话新接入方");
  await newProviderForm.getByRole("button", { name: "出变更计划" }).click();
  const newProviderDialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
  await newProviderDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
  let newProviderOp = null;
  try {
    const parsed = JSON.parse(planRequests[beforeNewPlan] || "{}");
    newProviderOp = (parsed.ops ?? [])[0] ?? null;
  } catch {
    newProviderOp = null;
  }
  out.providerNewForm.submitted = {
    op: newProviderOp?.op ?? null,
    credentialRef: newProviderOp?.credential_ref ?? null,
    type: newProviderOp?.type ?? null,
    cardShowsTitle: (await newProviderDialog.innerText()).includes("新建 / 修改接入方 chat-new-provider"),
  };
  await newProviderDialog.getByRole("button", { name: "取消" }).click();
  await page.waitForTimeout(200);

  // 5c) M12.9：更换上游密钥表单（密码框）；计划请求只送网关，界面 / 响应 / 日志都不回显明文。
  out.setSecretForm = { shown: false };
  if (ids.provider) {
    secretValue = "sk-chat-secret-" + crypto.randomBytes(12).toString("hex");
    try {
      await askTool("propose_provider_set_secret", { id: ids.provider });
      const secretForm = page.locator("[data-testid=a2ui-form]").last();
      await secretForm.waitFor({ timeout: 20000 });
      const secretInput = secretForm.locator("#a2ui-secret");
      const secretFormText = await secretForm.innerText();
      const beforeSecretPlan = planRequests.length;
      const beforeSecretResp = planResponses.length;
      await secretInput.fill(secretValue);
      await secretForm.getByRole("button", { name: "出变更计划" }).click();
      const secretDialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
      await secretDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
      await page.waitForTimeout(300);
      const dialogText = await secretDialog.innerText();
      const pageNow = await page.evaluate(() => document.body.innerText);
      let sentOp = null;
      try {
        const parsed = JSON.parse(planRequests[beforeSecretPlan] || "{}");
        sentOp = (parsed.ops ?? [])[0] ?? null;
      } catch {
        sentOp = null;
      }
      const respBodies = planResponses.slice(beforeSecretResp).join("\n");
      out.setSecretForm = {
        shown: true,
        passwordInput: (await secretInput.getAttribute("type")) === "password",
        showsHint: secretFormText.includes("当前密钥掩码") && secretFormText.includes("当前密钥指纹"),
        sentToPlan: sentOp?.op === "provider.set_secret" && sentOp?.secret === secretValue,
        cardHasLabel: dialogText.includes("换密钥"),
        noEchoInPlan: !dialogText.includes(secretValue) && !respBodies.includes(secretValue) && !pageNow.includes(secretValue),
      };
      await secretDialog.getByRole("button", { name: "取消" }).click();
      await page.waitForTimeout(200);
      const afterValue = await secretInput.inputValue().catch(() => "__missing__");
      out.setSecretForm.cleared = afterValue === "";
    } catch {
      out.setSecretForm = { shown: false };
    }
  }

  // 5d) M12.12-A：密钥轮换表单（key.create + key.set_expiry），敏感操作走再认证；真应用后明文只在面板出现一次
  out.keyRotateForm = { shown: false };
  try {
    await askTool("propose_key_rotate", { id: "vk-chat" });
    const rotateForm = page.locator("[data-testid=a2ui-form]").last();
    await rotateForm.waitFor({ timeout: 20000 });
    const rotateFormText = await rotateForm.innerText();
    const beforeRotatePlan = planRequests.length;
    await rotateForm.getByRole("button", { name: "出变更计划" }).click();
    const rotateDialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
    await rotateDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
    let rotateOps = [];
    try {
      rotateOps = JSON.parse(planRequests[beforeRotatePlan] || "{}").ops ?? [];
    } catch {
      rotateOps = [];
    }
    out.keyRotateForm = {
      shown: true,
      hasGraceField: rotateFormText.includes("旧密钥宽限期"),
      planOps: rotateOps.map((item) => item.op),
      newKeyFromOldSubject: rotateOps[0]?.op === "key.create" && rotateOps[0]?.user_id === "subj-chat" && rotateOps[0]?.organization_id === "org-chat" && String(rotateOps[0]?.note ?? "").includes("轮换自 vk-chat"),
      oldExpirySet: rotateOps[1]?.op === "key.set_expiry" && rotateOps[1]?.id === "vk-chat" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(rotateOps[1]?.expires_at ?? ""),
      reauthShown: (await rotateDialog.locator("#action-confirm-password").count()) === 1,
    };
    await rotateDialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
    await rotateDialog.getByRole("button", { name: "确认并应用" }).click();
    await page.getByText("密钥明文，只显示这一次").last().waitFor({ timeout: 30000 });
    const bodyWithSecret = await page.evaluate(() => document.body.innerText);
    const rotateSecret = (bodyWithSecret.match(/\bagw-[A-Za-z0-9_-]+-[0-9a-f]{64}\b/) ?? [""])[0];
    out.keyRotateForm.applied = { secretLooksRight: /^agw-t1-[0-9a-f]{64}$/.test(rotateSecret), bannerShown: rotateSecret.length > 0 };
    await page.getByRole("button", { name: "我已保存" }).click();
    await page.waitForTimeout(300);
    const bodyAfterClose = await page.evaluate(() => document.body.innerText);
    out.keyRotateForm.secretGoneAfterClose = Boolean(rotateSecret) && !bodyAfterClose.includes(rotateSecret);
    const keysAfterRotate = await page.evaluate(() => fetch("/api/keys").then((r) => r.json()));
    out.keyRotateForm.oldExpiresSet = Boolean((keysAfterRotate.keys ?? []).find((k) => k.id === "vk-chat")?.expires_at);
    out.keyRotateForm.newKeyCreated = (keysAfterRotate.keys ?? []).some((k) => k.note === "轮换自 vk-chat");
  } catch (err) {
    const dialogText = await page.locator("[role=dialog]").last().innerText().catch(() => "");
    const lastPlan = planResponses[planResponses.length - 1] ?? "";
    await closeAnyDialog().catch(() => undefined);
    out.keyRotateForm = { shown: false, error: String(err).slice(0, 300), dialogText: dialogText.slice(0, 400), lastPlan: lastPlan.slice(0, 400) };
  }

  // 5e) M12.12-A：重载网关表单 → 独立确认框 → 真调重载接口（网关可达时）并如实显示结果
  out.reloadDialog = { shown: false };
  try {
    await askTool("propose_reload", {});
    const reloadForm = page.locator("[data-testid=a2ui-form]").last();
    await reloadForm.waitFor({ timeout: 20000 });
    const reloadFormText = await reloadForm.innerText();
    await reloadForm.getByRole("button", { name: "下一步：确认重载" }).click();
    const reloadDialog = await openConfirmDialog("确认重载网关");
    const gatewayUp = await fetch(GATEWAY_URL + "/healthz").then((r) => r.ok).catch(() => false);
    if (gatewayUp) {
      await confirmButton(reloadDialog).click();
      await reloadDialog.getByText("已重载", { exact: false }).first().waitFor({ timeout: 20000 });
      out.reloadDialog = {
        shown: true,
        formHasScope: reloadFormText.includes("重新读取登记库"),
        confirmed: true,
        resultShown: (await reloadDialog.innerText()).includes("已重载"),
      };
      await finishDialog(reloadDialog);
    } else {
      await reloadDialog.getByRole("button", { name: "取消", exact: true }).click();
      out.reloadDialog = { shown: true, formHasScope: reloadFormText.includes("重新读取登记库"), confirmed: false, skippedGatewayDown: true };
    }
    await page.waitForTimeout(200);
  } catch {
    out.reloadDialog = { shown: false };
  }

  // 5f) M12.12-A：统计时区表单（setting.upsert usage.day_offset），预览确认取消不落库
  out.settingForm = { shown: false };
  try {
    await askTool("propose_setting_upsert", {});
    const settingForm = page.locator("[data-testid=a2ui-form]").last();
    await settingForm.waitFor({ timeout: 20000 });
    const settingFormText = await settingForm.innerText();
    const beforeSettingPlan = planRequests.length;
    await settingForm.locator("#a2ui-value").fill("+09:00");
    await settingForm.getByRole("button", { name: "出变更计划" }).click();
    const settingDialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
    await settingDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
    let settingOps = [];
    try {
      settingOps = JSON.parse(planRequests[beforeSettingPlan] || "{}").ops ?? [];
    } catch {
      settingOps = [];
    }
    const settingCard = await settingDialog.innerText();
    out.settingForm = {
      shown: true,
      hasTimezoneFields: settingFormText.includes("当前统计时区") && settingFormText.includes("日汇总实况"),
      op: settingOps[0] ?? null,
      cardMentionsSetting: settingCard.includes("统计设置") || settingCard.includes("usage.day_offset"),
    };
    await settingDialog.getByRole("button", { name: "取消" }).click();
    await page.waitForTimeout(200);
  } catch {
    out.settingForm = { shown: false };
  }

  // 5g) M12.12-B：账号与权限写表单（创建→重发邀请→激活→改角色→停用→启用→重置密码）；邀请链接一次性、密码零明文
  out.accountFlow = { shown: false };
  try {
    await askTool("propose_account_create", {
      login_name: ACCOUNT_LOGIN,
      kind: "internal",
      role: "internal_readonly",
      display_name: "对话回归账号",
    });
    const createForm = page.locator("[data-testid=a2ui-form]").last();
    await createForm.waitFor({ timeout: 20000 });
    const createFormText = await createForm.innerText();
    await createForm.getByRole("button", { name: "下一步：确认创建", exact: true }).click();
    const createDialog = await openConfirmDialog("确认创建账号");
    const createDialogText = await createDialog.innerText();
    await confirmButton(createDialog).click();
    await createDialog.getByText("已创建账号", { exact: false }).waitFor({ timeout: 20000 });
    await finishDialog(createDialog);
    await page.getByText("一次性邀请链接，只显示这一次").last().waitFor({ timeout: 20000 });
    const firstInviteUrl = (await page.locator("code.break-all").filter({ hasText: "/accept-invite#token=" }).last().innerText()).trim();
    const firstInviteToken = decodeURIComponent(firstInviteUrl.split("#token=")[1] ?? "");
    inviteTokens.push(firstInviteToken);
    const afterCreate = await page.evaluate(() => fetch("/api/auth/accounts").then((r) => r.json()));
    const acct = (afterCreate.accounts ?? []).find((item) => item.login_name === ACCOUNT_LOGIN);
    createdAccountId = acct?.id ?? "";
    out.accountFlow = {
      shown: true,
      formFields: ["登录名", "账号类型", "初始角色"].every((label) => createFormText.includes(label)),
      dialogShown:
        ["改了什么：", "影响哪些模型组：", "是否需要重载：", "初始角色 internal_readonly"].every((text) => createDialogText.includes(text)),
      createdRole: acct?.role ?? null,
      accountIdLooksRight: createdAccountId.startsWith("u-"),
      firstInviteShown: /\/accept-invite#token=/.test(firstInviteUrl),
    };
    await page.getByRole("button", { name: "我已保存", exact: true }).click();
    await page.waitForTimeout(250);
    const pageAfterInviteClose = await page.evaluate(() => document.body.innerText);
    out.accountFlow.inviteGoneAfterClose = Boolean(firstInviteToken) && !pageAfterInviteClose.includes(firstInviteToken);

    // 重发邀请（待激活）→ 旧链接失效、新链接激活账号
    await askTool("propose_account_invite", { id: createdAccountId });
    const inviteForm = page.locator("[data-testid=a2ui-form]").last();
    await inviteForm.waitFor({ timeout: 20000 });
    await inviteForm.getByRole("button", { name: "下一步：确认重发邀请", exact: true }).click();
    const inviteDialog = await openConfirmDialog("确认重发邀请");
    const inviteCardText = await inviteDialog.innerText();
    await confirmButton(inviteDialog).click();
    await inviteDialog.getByText("已重发邀请", { exact: false }).waitFor({ timeout: 20000 });
    await finishDialog(inviteDialog);
    await page.getByText("一次性邀请链接，只显示这一次").last().waitFor({ timeout: 20000 });
    const secondInviteUrl = (await page.locator("code.break-all").filter({ hasText: "/accept-invite#token=" }).last().innerText()).trim();
    const secondInviteToken = decodeURIComponent(secondInviteUrl.split("#token=")[1] ?? "");
    inviteTokens.push(secondInviteToken);
    const oldInvite = await page.evaluate(async (token) => {
      const res = await fetch("/api/auth/invite/info", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token }) });
      return res.json().catch(() => ({}));
    }, firstInviteToken);
    out.accountFlow.reinviteNewLink = Boolean(secondInviteToken) && secondInviteUrl !== firstInviteUrl && oldInvite.valid === false && inviteCardText.includes("重发一次性邀请链接");
    await page.getByRole("button", { name: "我已保存", exact: true }).click();
    await page.waitForTimeout(250);
    const accepted = await page.evaluate(async ({ token, password }) => {
      const res = await fetch("/api/auth/invite/accept", { method: "POST", credentials: "omit", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token, password }) });
      return { status: res.status, body: await res.json().catch(() => ({})) };
    }, { token: secondInviteToken, password: ACCOUNT_PASS });
    out.accountFlow.activated = accepted.status === 200 && accepted.body.activated === true;

    // 改角色
    await askTool("propose_account_role", { id: createdAccountId });
    const roleForm = page.locator("[data-testid=a2ui-form]").last();
    await roleForm.waitFor({ timeout: 20000 });
    const roleFormText = await roleForm.innerText();
    await roleForm.locator("#a2ui-role").selectOption("ops");
    await roleForm.getByRole("button", { name: "下一步：确认改角色", exact: true }).click();
    const roleDialog = await openConfirmDialog("确认修改账号角色");
    const roleCardText = await roleDialog.innerText();
    await confirmButton(roleDialog).click();
    await roleDialog.getByText("已把 ", { exact: false }).waitFor({ timeout: 20000 });
    const roleResultText = await roleDialog.innerText();
    await finishDialog(roleDialog);
    const afterRole = await page.evaluate(() => fetch("/api/auth/accounts").then((r) => r.json()));
    out.accountFlow.roleChanged = roleFormText.includes("当前角色") && roleCardText.includes("的角色为 ops") && roleResultText.includes("ops") && (afterRole.accounts ?? []).find((item) => item.id === createdAccountId)?.role === "ops";

    // 停用
    await askTool("propose_account_disable", { id: createdAccountId });
    const disableForm = page.locator("[data-testid=a2ui-form]").last();
    await disableForm.waitFor({ timeout: 20000 });
    await disableForm.getByRole("button", { name: "下一步：确认停用", exact: true }).click();
    const disableDialog = await openConfirmDialog("确认停用账号");
    await disableDialog.getByText("停用登录账号", { exact: false }).waitFor({ timeout: 20000 });
    await confirmButton(disableDialog).click();
    await disableDialog.getByText("已停用账号", { exact: false }).waitFor({ timeout: 20000 });
    await finishDialog(disableDialog);
    const afterDisable = await page.evaluate(() => fetch("/api/auth/accounts").then((r) => r.json()));
    out.accountFlow.disabled = (afterDisable.accounts ?? []).find((item) => item.id === createdAccountId)?.status === "disabled";

    // 启用
    await askTool("propose_account_enable", { id: createdAccountId });
    const enableForm = page.locator("[data-testid=a2ui-form]").last();
    await enableForm.waitFor({ timeout: 20000 });
    await enableForm.getByRole("button", { name: "下一步：确认启用", exact: true }).click();
    const enableDialog = await openConfirmDialog("确认启用账号");
    await enableDialog.getByText("启用登录账号", { exact: false }).waitFor({ timeout: 20000 });
    await confirmButton(enableDialog).click();
    await enableDialog.getByText("已启用账号", { exact: false }).waitFor({ timeout: 20000 });
    await finishDialog(enableDialog);
    const afterEnable = await page.evaluate(() => fetch("/api/auth/accounts").then((r) => r.json()));
    out.accountFlow.enabled = (afterEnable.accounts ?? []).find((item) => item.id === createdAccountId)?.status === "active";

    // 重置密码：先错管理员密码，再正确
    await askTool("propose_account_reset_password", { id: createdAccountId });
    const resetForm = page.locator("[data-testid=a2ui-form]").last();
    await resetForm.waitFor({ timeout: 20000 });
    await resetForm.getByRole("button", { name: "下一步：确认重置密码", exact: true }).click();
    const resetDialog = await openConfirmDialog("确认重置账号密码");
    await resetDialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
    const fillReset = async (adminPwd) => {
      await resetDialog.locator("#chat-reset-new-password").fill(ACCOUNT_NEW_PASS);
      await resetDialog.locator("#chat-reset-confirm-password").fill(ACCOUNT_NEW_PASS);
      await resetDialog.locator("#action-confirm-password").fill(adminPwd);
      await confirmButton(resetDialog).click();
    };
    await fillReset(TEST_PASSWORD + "-wrong");
    await resetDialog.getByText("管理员密码不正确。", { exact: false }).waitFor({ timeout: 20000 });
    const stillResetOpen = await resetDialog.locator("#action-confirm-password").count();
    const mustChangeAfterWrong = await page.evaluate(async (id) => {
      const res = await fetch("/api/auth/accounts").then((r) => r.json());
      return (res.accounts ?? []).find((item) => item.id === id)?.must_change_password;
    }, createdAccountId);
    await fillReset(TEST_PASSWORD);
    await resetDialog.getByText("已重置 ", { exact: false }).waitFor({ timeout: 20000 });
    const resetDoneText = await resetDialog.innerText();
    await finishDialog(resetDialog);
    await page.waitForTimeout(250);
    const afterReset = await page.evaluate(() => fetch("/api/auth/accounts").then((r) => r.json()));
    const resetRow = (afterReset.accounts ?? []).find((item) => item.id === createdAccountId);
    const bodyAfterReset = await page.evaluate(() => document.body.innerText);
    const storageAfterReset = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
    out.accountFlow.resetPassword = {
      wrongRejected: stillResetOpen === 1 && mustChangeAfterWrong === false,
      doneShown: resetDoneText.includes("已重置") && resetRow?.must_change_password === true,
      noPasswordInPage: ![...accountSecrets, TEST_PASSWORD].some((s) => bodyAfterReset.includes(s) || storageAfterReset.includes(s)),
    };

    // 账号操作进入 M9.10 权限审计视图（/api/changes?category=permission），且不含密码与邀请 token
    const auditData = await page.evaluate(async () => (await fetch("/api/changes?category=permission&limit=200")).json());
    const auditOps = new Set();
    for (const row of auditData.changes ?? []) {
      for (const op of row.ops ?? []) {
        if (op.id === ACCOUNT_LOGIN) auditOps.add(op.op);
      }
    }
    const expectedAuditOps = ["account.create", "account.invite", "account.role", "account.disable", "account.enable", "account.reset_password"];
    const auditBlob = JSON.stringify(auditData);
    out.accountFlow.audit = {
      ops: expectedAuditOps.every((op) => auditOps.has(op)),
      seen: expectedAuditOps.filter((op) => auditOps.has(op)),
      noSecret: ![ACCOUNT_PASS, ACCOUNT_NEW_PASS, ...inviteTokens].some((value) => Boolean(value) && auditBlob.includes(value)),
    };
  } catch (err) {
    out.accountFlow = { shown: false, error: String(err).slice(0, 200) };
  }

  // 5h) M12.12-B：立即备份表单 → 确认框 → 临时备份目录生成快照；取消不再新增
  out.backupFlow = { shown: false };
  try {
    const countBundles = () => (fs.existsSync(BACKUP_DIR) ? fs.readdirSync(BACKUP_DIR).filter((name) => name.startsWith("backup-")).length : 0);
    const beforeBundles = countBundles();
    await askTool("propose_backup", {});
    const backupForm = page.locator("[data-testid=a2ui-form]").last();
    await backupForm.waitFor({ timeout: 20000 });
    const backupFormText = await backupForm.innerText();
    await backupForm.getByRole("button", { name: "下一步：确认备份", exact: true }).click();
    const backupDialog = await openConfirmDialog("确认立即备份");
    const backupCardText = await backupDialog.innerText();
    await confirmButton(backupDialog).click();
    await backupDialog.getByText("已生成备份", { exact: false }).waitFor({ timeout: 60000 });
    const backupDoneText = await backupDialog.innerText();
    const afterBundles = countBundles();
    const newest = fs.existsSync(BACKUP_DIR) ? fs.readdirSync(BACKUP_DIR).filter((name) => name.startsWith("backup-")).sort().pop() : "";
    const manifestExists = newest ? fs.existsSync(path.join(BACKUP_DIR, newest, "manifest.json")) : false;
    out.backupFlow = {
      shown: true,
      formHasScope: backupFormText.includes("将执行") && backupFormText.includes("恢复只在停机窗口"),
      reviewCardHasBackupScope:
        backupCardText.includes("立即备份四个数据库") && backupCardText.includes("改了什么：") &&
        backupCardText.includes("影响哪些模型组：") && backupCardText.includes("是否需要重载："),
      resultShown: backupDoneText.includes("已生成备份"),
      bundleCreated: afterBundles === beforeBundles + 1 && manifestExists,
    };
    await finishDialog(backupDialog);
    await askTool("propose_backup", {});
    const backupForm2 = page.locator("[data-testid=a2ui-form]").last();
    await backupForm2.waitFor({ timeout: 20000 });
    await backupForm2.getByRole("button", { name: "下一步：确认备份", exact: true }).click();
    const backupDialog2 = await openConfirmDialog("确认立即备份");
    await backupDialog2.getByRole("button", { name: "取消", exact: true }).click();
    await page.waitForTimeout(200);
    out.backupFlow.cancelNoNewBundle = countBundles() === afterBundles;

    // 失败可重试：备份目录临时只读，确认后显示失败原因；恢复权限后在同一确认卡重试成功（失败后重新预览取新令牌）
    let failureShown = false;
    let retrySucceeded = false;
    try {
      fs.chmodSync(BACKUP_DIR, 0o555);
      await askTool("propose_backup", {});
      const backupForm3 = page.locator("[data-testid=a2ui-form]").last();
      await backupForm3.waitFor({ timeout: 20000 });
      await backupForm3.getByRole("button", { name: "下一步：确认备份", exact: true }).click();
      const backupDialog3 = await openConfirmDialog("确认立即备份");
      await confirmButton(backupDialog3).click();
      await backupDialog3.getByText(/备份暂存目录建不了|备份目录不可用/).waitFor({ timeout: 60000 });
      const retryButton = confirmButton(backupDialog3);
      const retryButtonVisible = (await retryButton.count()) === 1;
      const failedText = await backupDialog3.innerText();
      failureShown = retryButtonVisible && /备份暂存目录建不了|备份目录不可用/.test(failedText);
      fs.chmodSync(BACKUP_DIR, 0o755);
      await retryButton.click();
      await backupDialog3.getByText("已生成备份", { exact: false }).waitFor({ timeout: 60000 });
      retrySucceeded = true;
      await finishDialog(backupDialog3);
    } finally {
      try {
        fs.chmodSync(BACKUP_DIR, 0o755);
      } catch {
        // 权限已恢复或目录已清理
      }
    }
    out.backupFlow.failureShown = failureShown;
    out.backupFlow.retrySucceeded = retrySucceeded;
  } catch (err) {
    out.backupFlow = { shown: false, error: String(err).slice(0, 200) };
  }

  const waitNotice = async (pattern, timeout = 20000) => {
    const notice = page.getByText(pattern).last();
    await notice.waitFor({ timeout });
    return (await notice.innerText()).trim();
  };

  // 5i) M12.12：tracking_run 表单确认后直接调运行 / 重试接口（不走变更计划）
  out.trackingRunForm = { shown: false };
  try {
    await sendCallAndWaitForm("propose_tracking_run", { provider_id: "deepseek" });
    const runForm = page.locator("[data-testid=a2ui-form]").last();
    await runForm.waitFor({ timeout: 20000 });
    const runScope = await runForm.locator("#a2ui-scope").inputValue().catch(() => "");
    const beforeRun = directRequests.length;
    await runForm.getByRole("button", { name: "下一步：确认运行", exact: true }).click();
    const runDialog = await openConfirmDialog("确认执行上游跟踪运行");
    await runDialog.getByText("执行上游跟踪运行（接入方 deepseek）", { exact: false }).waitFor({ timeout: 20000 });
    await confirmButton(runDialog).click();
    const runNotice = await waitNotice(/^(运行完成|跟踪运行失败|已有一个跟踪运行)/, 30000);
    const runPath = directRequests.slice(beforeRun).find((item) => item === "/api/tracking/run") ?? "";
    await closeResultDialog(runDialog);

    await sendCallAndWaitForm("propose_tracking_run", { provider_id: "deepseek", source_id: "pricing" });
    const retryForm = page.locator("[data-testid=a2ui-form]").last();
    await retryForm.waitFor({ timeout: 20000 });
    const retryScope = await retryForm.locator("#a2ui-scope").inputValue().catch(() => "");
    const beforeRetry = directRequests.length;
    await retryForm.getByRole("button", { name: "下一步：确认运行", exact: true }).click();
    const retryDialog = await openConfirmDialog("确认重试数据源 deepseek/pricing");
    await confirmButton(retryDialog).click();
    const retryNotice = await waitNotice(/^(重试完成|跟踪运行失败|已有一个跟踪运行)/, 30000);
    const retryPath = directRequests.slice(beforeRetry).find((item) => item.includes("/api/tracking/providers/deepseek/sources/pricing/retry")) ?? "";
    await closeResultDialog(retryDialog);
    out.trackingRunForm = {
      shown: true,
      formHasScope: runScope.includes("仅运行接入方 deepseek"),
      runScope,
      runPath,
      runNotice,
      retryFormHasScope: retryScope.includes("仅重试接入方 deepseek 的数据源 pricing"),
      retryScope,
      retryPath,
      retryNotice,
    };
  } catch (err) {
    const dialogText = await page.locator("[role=dialog]").last().innerText().catch(() => "");
    await closeAnyDialog();
    out.trackingRunForm = { shown: false, error: String(err).slice(0, 200), dialogText: dialogText.slice(0, 500), lastRequests: directRequests.slice(-8) };
  }

  // 5j) M12.12：key_set_expiry 表单 → 预览变更计划（含日期时间选择器，取消不落库）
  out.keyExpiryForm = { shown: false };
  try {
    await sendCallAndWaitForm("propose_key_set_expiry", { id: "vk-chat" });
    const expiryForm = page.locator("[data-testid=a2ui-form]").last();
    await expiryForm.waitFor({ timeout: 20000 });
    const expiresValue = await setDateTime(page, expiryForm.locator("#a2ui-expires_at"), FUTURE_AT);
    const beforeExpiryPlan = planRequests.length;
    await expiryForm.getByRole("button", { name: "下一步：预览到期修改", exact: true }).click();
    const expiryDialog = page.locator("[role=dialog]").filter({ hasText: "对话表单" }).last();
    await expiryDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
    let expiryOps = [];
    try {
      expiryOps = JSON.parse(planRequests[beforeExpiryPlan] || "{}").ops ?? [];
    } catch {
      expiryOps = [];
    }
    const currentExpires = await expiryForm.locator("#a2ui-current_expires_at").inputValue().catch(() => "");
    out.keyExpiryForm = {
      shown: true,
      formHasCurrent: /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(currentExpires),
      currentExpires,
      expiresValue,
      op: expiryOps[0] ?? null,
    };
    await expiryDialog.getByRole("button", { name: "取消" }).click();
    await page.waitForTimeout(200);
  } catch (err) {
    const dialogText = await page.locator("[role=dialog]").last().innerText().catch(() => "");
    const lastPlan = planResponses[planResponses.length - 1] ?? "";
    await closeAnyDialog();
    out.keyExpiryForm = { shown: false, error: String(err).slice(0, 200), dialogText: dialogText.slice(0, 400), lastPlan: lastPlan.slice(0, 400) };
  }

  // 5k) M12.12：告警写表单直连告警接口（渠道 / 规则 / 静默 / 结束静默 / 确认事件 / 立即评估）
  out.alertsFlow = { shown: false };
  let alertStage = "init";
  try {
    const initial = await page.evaluate(() => fetch("/api/alerts?limit=200").then((r) => r.json()));
    const seeded = (initial.events ?? []).find((item) => item.title === "对话回归告警");
    const eventId = seeded?.id ?? null;

    alertStage = "channel";
    await sendCallAndWaitForm("propose_alert_channel_upsert", {
      id: "chat-reg-hook",
      kind: "webhook",
      name: "对话回归渠道",
    });
    const channelForm = page.locator("[data-testid=a2ui-form]").last();
    await channelForm.waitFor({ timeout: 20000 });
    await channelForm.locator("#a2ui-url_ref").fill("CHAT_REG_WEBHOOK");
    await channelForm.getByRole("button", { name: "下一步：确认保存渠道", exact: true }).click();
    const channelDialog = await openConfirmDialog("确认保存通知渠道");
    await channelDialog.getByText("chat-reg-hook", { exact: false }).waitFor({ timeout: 20000 });
    await confirmButton(channelDialog).click();
    const channelNotice = await waitNotice("通知渠道已保存：chat-reg-hook");
    await finishDialog(channelDialog);

    alertStage = "rule";
    await sendCallAndWaitForm("propose_alert_rule_upsert", {
      id: "chat-reg-rule",
      kind: "quota_threshold",
      name: "对话回归规则",
    });
    const ruleForm = page.locator("[data-testid=a2ui-form]").last();
    await ruleForm.waitFor({ timeout: 20000 });
    await ruleForm.locator("#a2ui-channel_ids").fill("chat-reg-hook");
    await ruleForm.locator("#a2ui-config_json").fill('{"thresholds": [50]}');
    await ruleForm.getByRole("button", { name: "下一步：确认保存规则", exact: true }).click();
    const ruleDialog = await openConfirmDialog("确认保存告警规则");
    await ruleDialog.getByText("chat-reg-rule", { exact: false }).waitFor({ timeout: 20000 });
    await confirmButton(ruleDialog).click();
    const ruleNotice = await waitNotice("告警规则已保存：chat-reg-rule");
    await finishDialog(ruleDialog);

    alertStage = "silence_add";
    await sendCallAndWaitForm("propose_alert_silence_add", {
      reason: "对话回归静默",
      hours: "1",
      kinds: "quota_threshold",
    });
    const silenceForm = page.locator("[data-testid=a2ui-form]").last();
    await silenceForm.waitFor({ timeout: 20000 });
    await silenceForm.getByRole("button", { name: "下一步：确认创建静默", exact: true }).click();
    const silenceDialog = await openConfirmDialog("确认创建告警静默窗口");
    await confirmButton(silenceDialog).click();
    const silenceNotice = await waitNotice("静默窗口已创建，持续 1 小时");
    await finishDialog(silenceDialog);
    const afterSilence = await page.evaluate(() => fetch("/api/alerts?limit=200").then((r) => r.json()));
    const silence = (afterSilence.silences ?? []).find((item) => item.reason === "对话回归静默");
    if (!silence) throw new Error("未找到新建的静默窗口");

    alertStage = "silence_end";
    await sendCallAndWaitForm("propose_alert_silence_end", { silence_id: silence.id });
    const endForm = page.locator("[data-testid=a2ui-form]").last();
    await endForm.waitFor({ timeout: 20000 });
    await endForm.getByRole("button", { name: "下一步：确认结束静默", exact: true }).click();
    const endDialog = await openConfirmDialog("确认立即结束静默窗口");
    await confirmButton(endDialog).click();
    const endNotice = await waitNotice("已结束静默窗口：" + silence.id);
    await finishDialog(endDialog);

    alertStage = "event_ack";
    await sendCallAndWaitForm("propose_alert_event_ack", { event_id: String(eventId) });
    const ackForm = page.locator("[data-testid=a2ui-form]").last();
    await ackForm.waitFor({ timeout: 20000 });
    const ackFormText = await ackForm.innerText();
    await ackForm.getByRole("button", { name: "下一步：确认告警事件", exact: true }).click();
    const ackDialog = await openConfirmDialog("确认告警事件");
    await confirmButton(ackDialog).click();
    const ackNotice = await waitNotice("已确认告警事件：" + eventId);
    await finishDialog(ackDialog);

    alertStage = "evaluate";
    await sendCallAndWaitForm("propose_alert_evaluate", {});
    const evalForm = page.locator("[data-testid=a2ui-form]").last();
    await evalForm.waitFor({ timeout: 20000 });
    await evalForm.getByRole("button", { name: "下一步：确认评估", exact: true }).click();
    const evalDialog = await openConfirmDialog("确认立即评估告警规则");
    await confirmButton(evalDialog).click();
    const evalNotice = await waitNotice(/^评估完成，新建 \d+ 条告警事件$/, 30000);
    await finishDialog(evalDialog);

    const overview = await page.evaluate(() => fetch("/api/alerts?limit=200").then((r) => r.json()));
    const channel = (overview.channels ?? []).find((item) => item.id === "chat-reg-hook");
    const rule = (overview.rules ?? []).find((item) => item.id === "chat-reg-rule");
    const silenceAfter = (overview.silences ?? []).find((item) => item.id === silence.id);
    const eventAfter = (overview.events ?? []).find((item) => item.id === eventId);
    out.alertsFlow = {
      shown: true,
      channelNotice,
      ruleNotice,
      channelSaved: channel?.id === "chat-reg-hook" && channel?.config?.url_ref === "CHAT_REG_WEBHOOK",
      ruleSaved: rule?.id === "chat-reg-rule" && (rule?.channel_ids ?? []).includes("chat-reg-hook") && (rule?.config?.thresholds ?? []).length === 1,
      silenceSaved: Boolean(silence) && silenceNotice.includes("静默窗口已创建"),
      silenceEnded: Boolean(silenceAfter) && silenceAfter.ends_at !== silence.ends_at && endNotice.includes(silence.id),
      eventAckPrefill: ackFormText.includes("未确认"),
      eventAcked: Boolean(eventId) && Boolean(eventAfter) && eventAfter.status !== "open" && ackNotice.includes(String(eventId)),
      evaluateNotice: evalNotice,
      evaluateFormHasScope: (await evalForm.locator("#a2ui-scope").inputValue().catch(() => "")).includes("不改规则"),
    };
  } catch (err) {
    await closeAnyDialog();
    out.alertsFlow = { shown: false, stage: alertStage, error: String(err).slice(0, 200) };
  }

  // 5l) M12.12：重算账期分摊草稿表单 → 直接调分摊接口
  out.costAllocationForm = { shown: false };
  try {
    await sendCallAndWaitForm("propose_cost_allocation_run", { period: "2026-12" });
    const allocationForm = page.locator("[data-testid=a2ui-form]").last();
    await allocationForm.waitFor({ timeout: 20000 });
    const beforeAllocation = directRequests.length;
    await allocationForm.getByRole("button", { name: "下一步：确认重算", exact: true }).click();
    const allocationDialog = await openConfirmDialog("确认重算分摊草稿");
    await confirmButton(allocationDialog).click();
    const allocationNotice = await waitNotice(/^(分摊草稿已重算|操作失败：)/, 30000);
    const allocationPath = directRequests.slice(beforeAllocation).find((item) => item === "/api/costs/allocation/run") ?? "";
    await closeResultDialog(allocationDialog);
    out.costAllocationForm = {
      shown: true,
      formHasScope: (await allocationForm.locator("#a2ui-scope").inputValue().catch(() => "")).includes("仅重算账期 2026-12"),
      path: allocationPath,
      notice: allocationNotice,
    };
  } catch (err) {
    await closeAnyDialog();
    out.costAllocationForm = { shown: false, error: String(err).slice(0, 200) };
  }

  // 5m) M12.12：订阅生命周期检查表单 → 二次验证对话框（错密码拒绝，正确密码执行）
  out.lifecycleDialog = { shown: false };
  try {
    await sendCallAndWaitForm("propose_subscription_lifecycle_run", {});
    const lifecycleForm = page.locator("[data-testid=a2ui-form]").last();
    await lifecycleForm.waitFor({ timeout: 20000 });
    await lifecycleForm.getByRole("button", { name: "下一步：确认检查", exact: true }).click();
    const lifecycleDialog = await openConfirmDialog("确认执行订阅生命周期检查");
    const passwordInput = lifecycleDialog.locator("#action-confirm-password");
    await passwordInput.waitFor({ timeout: 20000 });
    await passwordInput.fill(TEST_PASSWORD + "-wrong");
    await confirmButton(lifecycleDialog).click();
    await lifecycleDialog.getByText("密码不正确", { exact: false }).waitFor({ timeout: 20000 });
    const wrongRejected = (await lifecycleDialog.innerText()).includes("密码不正确");
    await passwordInput.fill(TEST_PASSWORD);
    await confirmButton(lifecycleDialog).click();
    await page.waitForFunction(
      () => /检查完成：|已有一轮订阅检查|订阅检查失败：/.test(document.body.innerText),
      null,
      { timeout: 30000 }
    );
    const lifecycleNotice = await page
      .getByText(/^(检查完成：|已有一轮订阅检查|订阅检查失败：)/)
      .last()
      .innerText();
    await closeResultDialog(lifecycleDialog);
    out.lifecycleDialog = {
      shown: true,
      formHasScope: (await lifecycleForm.locator("#a2ui-scope").inputValue().catch(() => "")).includes("二次验证"),
      wrongRejected,
      notice: lifecycleNotice.trim(),
    };
  } catch (err) {
    await closeAnyDialog();
    out.lifecycleDialog = { shown: false, error: String(err).slice(0, 200) };
  }

  // 5n) M12.12：同步上游模型清单表单 → 打开同步对话框并触发检测接口
  out.modelSyncForm = { shown: false };
  try {
    const providerId = ids.provider ?? "deepseek";
    await sendCallAndWaitForm("propose_model_sync", { provider_id: providerId });
    const syncForm = page.locator("[data-testid=a2ui-form]").last();
    await syncForm.waitFor({ timeout: 20000 });
    const beforeSync = directRequests.length;
    await syncForm.getByRole("button", { name: "下一步：检测上游模型", exact: true }).click();
    const syncDialog = page.locator("[data-testid=provider-model-sync-dialog]").last();
    await syncDialog.waitFor({ timeout: 20000 });
    const dialogText = await syncDialog.innerText();
    const syncPath = directRequests.slice(beforeSync).find((item) => item.includes("/api/providers/" + providerId + "/model-sync")) ?? "";
    await syncDialog.getByRole("button", { name: "关闭", exact: true }).click();
    await page.waitForTimeout(200);
    out.modelSyncForm = {
      shown: true,
      formHasScope: (await syncForm.locator("#a2ui-scope").inputValue().catch(() => "")).includes("只生成待确认的新增线路"),
      dialogTitle: dialogText.split("\n")[0] ?? "",
      path: syncPath,
      requestSeen: Boolean(syncPath),
    };
  } catch (err) {
    await closeAnyDialog();
    out.modelSyncForm = { shown: false, error: String(err).slice(0, 200) };
  }

  // 6) 上游把工具调用写成了 DSML 标记（DeepSeek V4 流式 + 自动选工具时会漏）：标记不得原样进面板。
  //    能解析的代为执行：「查了」多一行 list_keys、密钥表格多一张；解析不出来的要求重发，重发后调通 gateway_status。
  const countText = (source) => page.evaluate((src) => (document.body.innerText.match(new RegExp(src, "g")) ?? []).length, source);
  const beforeKeys = await countText("查了：[^\\n]*list_keys");
  const beforeTables = await page.getByText("虚拟密钥", { exact: true }).count();
  // 闸门坏了的表现是工具没执行、「查了」不涨——等不到就按没执行记，别让整支脚本在超时上崩掉
  try {
    await ask("泄漏一下密钥", async () => {
      await page.waitForFunction((prev) => (document.body.innerText.match(/查了：[^\n]*list_keys/g) ?? []).length > prev, beforeKeys, { timeout: 20000 });
      await page.waitForTimeout(600);
    });
  } catch {
    out.dsmlLeakTimedOut = true;
  }
  const leakText = await page.evaluate(() => document.body.innerText);
  out.dsmlLeak = {
    executed: (await countText("查了：[^\\n]*list_keys")) > beforeKeys,
    moreTables: (await page.getByText("虚拟密钥", { exact: true }).count()) > beforeTables,
    noMarkup: !leakText.includes("DSML"),
    noGiveUp: !leakText.includes("没能执行"),
  };
  // 8) 模型回空正文：工具结果都给了却什么都没说，服务端要催一句「直接给结论」，面板上得看到结论
  try {
    await ask("空答一下密钥", async () => {
      await page.getByText("结论：已经查到了。").last().waitFor({ timeout: 20000 });
    });
    out.emptyAnswerRetried = { conclusion: (await page.evaluate(() => document.body.innerText)).includes("结论：已经查到了。") };
  } catch {
    out.emptyAnswerRetried = { conclusion: false };
  }
  const beforeStatus = await countText("查了：[^\\n]*gateway_status");
  try {
    await ask("泄漏坏了", async () => {
      await page.waitForFunction((prev) => (document.body.innerText.match(/查了：[^\n]*gateway_status/g) ?? []).length > prev, beforeStatus, { timeout: 20000 });
      await page.waitForTimeout(400);
    });
  } catch {
    out.dsmlLeakBadTimedOut = true;
  }
  const badText = await page.evaluate(() => document.body.innerText);
  out.dsmlLeakBad = {
    retried: (await countText("查了：[^\\n]*gateway_status")) > beforeStatus,
    noMarkup: !badText.includes("DSML"),
    noGiveUp: !badText.includes("没能执行"),
  };

  // 7) 选路表按模型组出表：工具返回的是 groups（一个模型组一张表），协议列要有值（工具把 native_format 带出来了）。
  //    常驻网关没有路线就跳过（纯逻辑由 server.chat.a2ui --selftest 守）。
  const escapeRe = (text) => text.replace(/[.()[\]{}*+?^$|\\]/g, "\\$&");
  const liveRoutes = await fetch(GATEWAY_URL + "/admin/routes", { headers: { Authorization: "Bearer " + GATEWAY_ADMIN } })
    .then((r) => r.json())
    .catch(() => null);
  const firstGroup = (liveRoutes?.groups ?? [])[0];
  out.routesTable = null;
  if (firstGroup && (firstGroup.endpoints ?? []).length > 0) {
    const title = firstGroup.model + " 的尝试顺序";
    const beforeTitle = await countText(escapeRe(title));
    const beforeCalls = await countText("查了：[^\\n]*routes_for_model");
    await composer.fill("CALL routes_for_model " + JSON.stringify({ model: firstGroup.model }));
    await page.getByRole("button", { name: "发送" }).click();
    await page.waitForFunction((prev) => (document.body.innerText.match(/查了：[^\n]*routes_for_model/g) ?? []).length > prev, beforeCalls, { timeout: 20000 });
    await page.waitForTimeout(600);
    const text = await page.evaluate(() => document.body.innerText);
    out.routesTable = {
      title: (await countText(escapeRe(title))) > beforeTitle,
      firstEndpoint: text.includes(firstGroup.endpoints[0].id),
      format: !firstGroup.endpoints[0].native_format || text.includes(firstGroup.endpoints[0].native_format),
    };
  }


  // 9) M12.8：对话每轮日志落管理库，敏感信息先脱敏；按会话编号可查，界面 / 日志 / 库里都不留明文。
  const rawKey = "sk-" + "b".repeat(24);
  const beforeKeyLookup = await countText("查了：[^\\n]*list_keys");
  await ask("我的密钥是 " + rawKey + " 帮我看看", async () => {
    await page.waitForFunction(
      (prev) => (document.body.innerText.match(/查了：[^\n]*list_keys/g) ?? []).length > prev,
      beforeKeyLookup,
      { timeout: 20000 }
    );
    await page.waitForTimeout(800);
  });
  await page.waitForTimeout(400);
  const conversationId = await page.evaluate(() => window.localStorage.getItem("agw.chat.conversation") ?? "");
  const logsData = await page.evaluate(async (cid) => {
    const res = await fetch("/api/chat/logs?conversation_id=" + encodeURIComponent(cid) + "&limit=200");
    return { status: res.status, body: await res.json() };
  }, conversationId);
  const turns = logsData.body?.turns ?? [];
  const logsBlob = JSON.stringify(turns);
  const adminLogText = fs.readFileSync(ADMIN_LOG, "utf8");
  let dbBlob = "";
  try {
    dbBlob = sql(
      ADMIN_DB,
      "SELECT COALESCE(group_concat(user_message || '|' || answer || '|' || tool_calls_json || '|' || COALESCE(diagnostics_json,'') || '|' || COALESCE(error,''), '||'), '') FROM chat_turn_logs WHERE conversation_id = '" +
        conversationId.replace(/'/g, "''") +
        "';"
    );
  } catch {
    dbBlob = "";
  }
  out.logs = {
    status: logsData.status,
    conversationId: conversationId.startsWith("conv_"),
    redactedFlag: logsData.body?.redacted === true,
    turns: turns.length,
    toolCallsRecorded: turns.some((turn) => (turn.tool_calls ?? []).some((call) => call.name === "list_keys")),
    errorRecorded: turns.some((turn) => turn.status === "error" && Boolean(turn.error)),
    diagnosticRecorded: turns.some((turn) => (turn.diagnostics ?? []).length > 0),
    userMessageRedacted: turns.some((turn) => String(turn.user_message ?? "").includes("[已脱敏]")),
    noRawKeyInLogs: !logsBlob.includes(rawKey) && !adminLogText.includes(rawKey) && !dbBlob.includes(rawKey),
    noSecretInLogs: !logsBlob.includes(secretValue) && !adminLogText.includes(secretValue) && !dbBlob.includes(secretValue),
    noTestKeyInDb: !dbBlob.includes(TEST_KEY) && !logsBlob.includes(TEST_KEY),
    noAccountSecretsInLogs: ![...accountSecrets, ...inviteTokens].some((value) => Boolean(value) && (logsBlob.includes(value) || adminLogText.includes(value) || dbBlob.includes(value))),
  };

  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m12-chat-1440.png") });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m12-chat-1280.png") });
  out.overflow1280 = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth };
  });

  // 5) 密钥零暴露
  const pageText = await page.evaluate(() => document.body.innerText);
  const logText = fs.readFileSync(ADMIN_LOG, "utf8");
  // 面板会显示本人刚发出的提问原文，模拟密钥出现在提问里属预期；这里只断言服务端密钥与换密钥明文不回显。
  const sensitiveInPage = [TEST_KEY, secretValue, ...accountSecrets, ...inviteTokens].some((value) => Boolean(value) && pageText.includes(value));
  const sensitiveInLog = [TEST_KEY, secretValue, rawKey, ...accountSecrets, ...inviteTokens].some((value) => Boolean(value) && logText.includes(value));
  out.leak = {
    inPage: sensitiveInPage,
    inLog: sensitiveInLog,
  };
} catch (err) {
  out.crash = String(err?.stack ?? err).slice(0, 2000);
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  // 清理本次创建的回归账号（只删该登录名相关的账号、会话、邀请、角色与权限审计行）
  if (createdAccountId || ACCOUNT_LOGIN) {
    try {
      const login = ACCOUNT_LOGIN.replace(/'/g, "''");
      const acctSub = "(SELECT id FROM admin_accounts WHERE login_name='" + login + "')";
      sql(
        ADMIN_DB,
        "BEGIN;" +
          "DELETE FROM admin_reauth_tokens WHERE account_id IN " + acctSub + " OR session_id IN (SELECT id FROM admin_sessions WHERE account_id IN " + acctSub + ");" +
          "DELETE FROM admin_sessions WHERE account_id IN " + acctSub + ";" +
          "DELETE FROM admin_invitations WHERE account_id IN " + acctSub + ";" +
          "DELETE FROM admin_account_roles WHERE account_id IN " + acctSub + ";" +
          "DELETE FROM admin_auth_events WHERE target_account_id IN " + acctSub + " OR login_name='" + login + "';" +
          "DELETE FROM admin_accounts WHERE login_name='" + login + "';" +
          "COMMIT;"
      );
      out.accountCleanup = true;
    } catch {
      out.accountCleanup = false;
    }
  }
  try {
    execFileSync("rm", ["-rf", WORK]);
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
}

const checks = {
  noUncaughtCrash: !out.crash,
  indexHtmlRevalidates: out.indexHead?.status === 200 && out.indexHead?.cache === "no-cache",
  panelIsReal: out.panel?.agent >= 1 && out.panel?.model === true && out.panel?.noPrototypeBadge === true,
  keysTableRenders: out.keysTable?.prefix === true && out.keysTable?.status === true && out.keysTable?.noHash === true,
  keysDefaultAttributionColumn: out.keysTable?.hasDefaultColumn === true && out.keysTable?.showsDefaultProject === true && out.keysTable?.showsDefaultApplication === true && out.keysTable?.showsDefaultTool === true,
  toolTurnCarriesReasoning: out.toolTurnNoBadRequest === true,
  usageChartAndTable: out.usage?.chart >= 1 && out.usage?.orgRow === true && out.usage?.table === true,
  formOpensPlanAndCancelIsClean: out.form?.shown >= 1 && out.form?.hasFormAction === true && out.formOpensPlan === true,
  errorIsReadable: out.error === true,
  noKeyLeak: out.leak?.inPage === false && out.leak?.inLog === false,
  narrowScreenNoOverflow: out.overflow1280 !== undefined && out.overflow1280.scrollW <= out.overflow1280.clientW + 1,
  readToolsAllCovered:
    Array.isArray(out.readExpected) &&
    out.readExpected.length > 0 &&
    Object.keys(out.readTools ?? {}).length === out.readExpected.length &&
    out.readExpected.every((name) => out.readTools?.[name] === true),
  noMissingToolDiagnostics: out.readToolErrors === false,
  officialDraftToolCovered: out.readTools?.list_official_price_drafts === true,
  officialDraftFormPrefill: out.officialDraftForm?.priceId === "deepseek-deepseek-flash" && out.officialDraftForm?.priceModel === "deepseek-flash" && out.officialDraftForm?.priceInput === "2000000" && out.officialDraftForm?.priceEffectiveIsNow === true && out.officialDraftForm?.priceEffectivePicker === true && out.officialDraftForm?.pricePlanOp === "price.publish" && out.officialDraftForm?.ruleId === "deepseek-deepseek-flash-rule" && out.officialDraftForm?.ruleBasePrice === "deepseek-deepseek-flash" && out.officialDraftForm?.ruleHasTextarea === true && (out.officialDraftForm?.ruleJson ?? "").includes("include_base_price"),
  writeFormsAllCovered:
    Array.isArray(out.writeExpected) &&
    out.writeExpected.length >= 14 &&
    Object.keys(out.writeForms ?? {}).length === out.writeExpected.length &&
    out.writeExpected.every((name) => out.writeForms?.[name] === true),
  confirmCardThreeItems: Object.values(out.confirmCards ?? {}).every(
    (card) => card.includes("改了什么：") && card.includes("影响哪些模型组：") && card.includes("是否需要重载：")
  ),
  writeCancelLeavesStoreUntouched: out.writeCancel?.same === true,
  keyFormSaysNoModelGroups: out.keyCardSaysNotModels === true,
  // M2.1：接入方表单带上目录四列（类型 / 官网 / 取密钥地址 / 排序）
  providerFormHasCatalogFields: JSON.stringify(out.providerFormFields ?? []) === JSON.stringify(["接入方类型", "官网", "去取密钥的地址", "排序"]),
  dsmlLeakParsedAndExecuted: out.dsmlLeak !== undefined && Object.values(out.dsmlLeak).every((value) => value === true),
  dsmlLeakUnparseableRetried: out.dsmlLeakBad !== undefined && Object.values(out.dsmlLeakBad).every((value) => value === true),
  routesTablePerModelGroup: out.routesTable == null || Object.values(out.routesTable).every((value) => value === true),
  emptyAnswerRetried: out.emptyAnswerRetried?.conclusion === true,
  // P3：配置类请求先出表单（空 id 也出空表单）；credential_ref 自动生成不再手填
  providerNewFormFromRequest: out.providerNewForm?.autoForm === true && out.providerNewForm?.noCredentialRefField === true && out.providerNewForm?.hasCatalog === true,
  providerNewPlanAutoCredentialRef: out.providerNewForm?.submitted?.op === "provider.upsert" && out.providerNewForm?.submitted?.credentialRef === "CHAT_NEW_PROVIDER_API_KEY" && out.providerNewForm?.submitted?.type === "custom" && out.providerNewForm?.submitted?.cardShowsTitle === true,
  setSecretFormIsPasswordAndRedacted: out.setSecretForm?.shown === true && out.setSecretForm?.passwordInput === true && out.setSecretForm?.showsHint === true && out.setSecretForm?.sentToPlan === true && out.setSecretForm?.cardHasLabel === true && out.setSecretForm?.noEchoInPlan === true && out.setSecretForm?.cleared === true,
  // M12.12-A：密钥轮换 / 重载 / 统计时区三个写表单
  keyRotateFormAndApply: out.keyRotateForm?.shown === true && out.keyRotateForm?.hasGraceField === true && JSON.stringify(out.keyRotateForm?.planOps) === JSON.stringify(["key.create", "key.set_expiry"]) && out.keyRotateForm?.newKeyFromOldSubject === true && out.keyRotateForm?.oldExpirySet === true && out.keyRotateForm?.reauthShown === true && out.keyRotateForm?.applied?.secretLooksRight === true && out.keyRotateForm?.secretGoneAfterClose === true && out.keyRotateForm?.oldExpiresSet === true && out.keyRotateForm?.newKeyCreated === true,
  reloadConfirmFlow: out.reloadDialog?.shown === true && out.reloadDialog?.formHasScope === true && (out.reloadDialog?.confirmed === true || out.reloadDialog?.skippedGatewayDown === true),
  settingTimezoneForm: out.settingForm?.shown === true && out.settingForm?.hasTimezoneFields === true && out.settingForm?.op?.op === "setting.upsert" && out.settingForm?.op?.key === "usage.day_offset" && out.settingForm?.op?.value === "+09:00" && out.settingForm?.cardMentionsSetting === true,
  // M12.12-B：账号与权限写表单 + 立即备份
  accountFlow: out.accountFlow?.shown === true && out.accountFlow?.formFields === true && out.accountFlow?.dialogShown === true && out.accountFlow?.createdRole === "internal_readonly" && out.accountFlow?.accountIdLooksRight === true && out.accountFlow?.firstInviteShown === true && out.accountFlow?.inviteGoneAfterClose === true && out.accountFlow?.reinviteNewLink === true && out.accountFlow?.activated === true && out.accountFlow?.roleChanged === true && out.accountFlow?.disabled === true && out.accountFlow?.enabled === true && out.accountFlow?.resetPassword?.wrongRejected === true && out.accountFlow?.resetPassword?.doneShown === true && out.accountFlow?.resetPassword?.noPasswordInPage === true && out.accountFlow?.audit?.ops === true && out.accountFlow?.audit?.noSecret === true,
  backupFlow: out.backupFlow?.shown === true && out.backupFlow?.formHasScope === true && out.backupFlow?.reviewCardHasBackupScope === true && out.backupFlow?.resultShown === true && out.backupFlow?.bundleCreated === true && out.backupFlow?.cancelNoNewBundle === true && out.backupFlow?.failureShown === true && out.backupFlow?.retrySucceeded === true,
  // M12.11 / M12.12 业务补充：新增只读工具、跟踪运行、密钥到期、告警、成本分摊、生命周期、模型同步
  trackingRunDirectForm:
    out.trackingRunForm?.shown === true &&
    out.trackingRunForm?.formHasScope === true &&
    out.trackingRunForm?.runPath === "/api/tracking/run" &&
    /^运行完成/.test(out.trackingRunForm?.runNotice ?? "") &&
    out.trackingRunForm?.retryFormHasScope === true &&
    Boolean(out.trackingRunForm?.retryPath) &&
    /^(重试完成|跟踪运行失败)/.test(out.trackingRunForm?.retryNotice ?? ""),
  keyExpiryPlanForm:
    out.keyExpiryForm?.shown === true &&
    out.keyExpiryForm?.formHasCurrent === true &&
    out.keyExpiryForm?.op?.op === "key.set_expiry" &&
    out.keyExpiryForm?.op?.id === "vk-chat" &&
    out.keyExpiryForm?.op?.expires_at === out.keyExpiryForm?.expiresValue,
  alertsFormsDirect:
    out.alertsFlow?.shown === true &&
    out.alertsFlow?.channelSaved === true &&
    out.alertsFlow?.ruleSaved === true &&
    out.alertsFlow?.silenceSaved === true &&
    out.alertsFlow?.silenceEnded === true &&
    out.alertsFlow?.eventAckPrefill === true &&
    out.alertsFlow?.eventAcked === true &&
    out.alertsFlow?.evaluateFormHasScope === true &&
    /^评估完成，新建 \d+ 条告警事件$/.test(out.alertsFlow?.evaluateNotice ?? ""),
  costAllocationDirectForm:
    out.costAllocationForm?.shown === true &&
    out.costAllocationForm?.formHasScope === true &&
    out.costAllocationForm?.path === "/api/costs/allocation/run" &&
    /^分摊草稿已重算：2026-12/.test(out.costAllocationForm?.notice ?? ""),
  lifecycleReauthDialog:
    out.lifecycleDialog?.shown === true &&
    out.lifecycleDialog?.formHasScope === true &&
    out.lifecycleDialog?.wrongRejected === true &&
    /^检查完成：/.test(out.lifecycleDialog?.notice ?? ""),
  modelSyncDialogFromForm:
    out.modelSyncForm?.shown === true &&
    out.modelSyncForm?.formHasScope === true &&
    out.modelSyncForm?.requestSeen === true &&
    (out.modelSyncForm?.dialogTitle ?? "").startsWith("同步 ") &&
    (out.modelSyncForm?.dialogTitle ?? "").includes("的上游模型清单"),
  chatLogsPersistedAndRedacted: out.logs?.status === 200 && out.logs?.conversationId === true && out.logs?.redactedFlag === true && out.logs?.turns >= 10 && out.logs?.toolCallsRecorded === true && out.logs?.errorRecorded === true && out.logs?.diagnosticRecorded === true && out.logs?.userMessageRedacted === true && out.logs?.noRawKeyInLogs === true && out.logs?.noSecretInLogs === true && out.logs?.noTestKeyInDb === true && out.logs?.noAccountSecretsInLogs === true,
  accountTestCleanedUp: out.accountCleanup === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
