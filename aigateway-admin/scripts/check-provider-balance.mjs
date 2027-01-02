// M2.6 WP05B 浏览器回归：上游余额与额度查询 + 现有页面面板联动（UT-E2E-01..22）。
// 自包含：临时 ADMIN_DB / 临时登记库 + 真实 uvicorn + Playwright route 拦截管理面数据接口
// 返回固定 fixture（不访问真实上游，网关地址指向不可用端口）；退出时清理进程与临时目录。
// 不打印口令、会话 Cookie 或邀请令牌明文。用法：npm run build && node scripts/check-provider-balance.mjs
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { chromium } from "./browser-runtime.mjs";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { requestWithConfirm } from "./confirm-helper.mjs";
import { nowAnchor, unreachableUrl, utcSeconds } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
const TMP = createTempDir("agw-provider-balance-");
const ADMIN_DB = path.join(TMP, "admin.db");
const REGISTRY_DB = path.join(TMP, "reg.db");
const LOG_FILE = path.join(TMP, "admin.log");
const PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "gw-" + crypto.randomBytes(16).toString("hex");
const children = [];
const secrets = [];
const sessionSecrets = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const localStamp = (iso) => {
  const date = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    date.getFullYear() +
    "-" +
    pad(date.getMonth() + 1) +
    "-" +
    pad(date.getDate()) +
    " " +
    pad(date.getHours()) +
    ":" +
    pad(date.getMinutes()) +
    ":" +
    pad(date.getSeconds())
  );
};
async function waitUntil(predicate, timeout = 10000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await sleep(50);
  }
  throw new Error("waitUntil timeout");
}
const logFd = fs.openSync(LOG_FILE, "a");

const P_ROOT = "root provider balance uat 0";
const P_COST = "cost provider balance uat 1";
const P_VIEWER = "viewer provider balance uat 2";
const P_EXT = "ext provider balance uat 3";
secrets.push(P_ROOT, P_COST, P_VIEWER, P_EXT);

const iso = (msAgo) => new Date(Date.now() - msAgo).toISOString().replace(/\.\d+Z$/, "Z");
const NOW = iso(0);
const TODAY = utcSeconds(nowAnchor()).slice(0, 10);
const FETCHED_AT = iso(0);
const FETCHED_LATER = iso(60e3);
const LAST_OK = iso(2 * 86400e3);
const RESET_5H = iso(-2 * 3600e3);
const RESET_WEEK = iso(-3 * 86400e3);

// 固定 fixture 里故意夹带未知字段：前端只读白名单字段，DOM 不得出现这些标记。
const LEAK_MARKERS = [
  "sk-should-never-render",
  "upstream-secret.example",
  "RAW-UPSTREAM-RESPONSE-should-never-render",
];

const PROVIDER_META = [
  { id: "deepseek-main", name: "DeepSeek 主号", type: "deepseek" },
  { id: "deepseek-zero", name: "DeepSeek 备用", type: "deepseek" },
  { id: "deepseek-zero2", name: "DeepSeek 零余额 2", type: "deepseek" },
  { id: "minmax-never", name: "MiniMax M Plan", type: "minimax-coding" },
  { id: "moonshot-fail", name: "Moonshot 失败样本", type: "moonshot" },
  { id: "moonshot-fail2", name: "Moonshot 失败样本 2", type: "moonshot" },
  { id: "openai-main", name: "OpenAI 主号", type: "openai" },
  { id: "zhipu-plan", name: "智谱 Coding Plan", type: "zhipu-coding" },
  { id: "zhipu-plan2", name: "智谱 Coding Plan 2", type: "zhipu-coding" },
];
const providerNameOf = (id) => PROVIDER_META.find((item) => item.id === id)?.name ?? id;

const PROVIDERS_API = PROVIDER_META.map((item, index) => ({
  id: item.id,
  name: item.name,
  credential_ref: "DEEPSEEK_API_KEY",
  enabled: true,
  endpoint_count: item.id === "deepseek-main" ? 1 : 0,
  logo: null,
  logo_color: null,
  type: item.type,
  website: null,
  api_key_url: null,
  sort_order: index,
  credential_mode: "env",
  credential_hint: null,
  credential_fingerprint: null,
}));

const PRESET_NAMES = {
  deepseek: "DeepSeek",
  "minimax-cn": "MiniMax 国内版",
  "zhipu-coding": "智谱 Coding Plan",
  openai: "OpenAI",
  minimax: "MiniMax 国际版",
  "minimax-coding": "MiniMax M Plan",
  moonshot: "Moonshot",
};
const PRESETS_API = Object.entries(PRESET_NAMES).map(([presetId, name]) => {
  const supported = ["deepseek", "zhipu-coding", "minimax-coding", "moonshot"].includes(presetId);
  return {
    preset_id: presetId,
    name,
    family: name,
    category: "official",
    protocols: ["openai_chat", "anthropic_messages"],
    base_urls: {
      openai_chat: "https://api.example.test/v1",
      anthropic_messages: "https://api.example.test/v1",
    },
    icon_key: presetId,
    brand_color: "#4D6BFE",
    website: null,
    api_key_url: null,
    models_url: null,
    models_auth: "bearer",
    balance: supported
      ? { status: "supported", adapter: "fixture", parser_version: 1, experimental: presetId !== "deepseek" }
      : { status: "unsupported", reason: "requires_admin_key" },
    default_models: [],
  };
});

const ENDPOINTS_API = [
  {
    id: "ds-ep1",
    provider_id: "deepseek-main",
    provider_name: "DeepSeek 主号",
    credential_ref: "DEEPSEEK_API_KEY",
    model_name: "deepseek-chat",
    native_format: "openai_chat",
    upstream_model: "deepseek-chat",
    base_url: "https://api.example.test/v1",
    model_kind: "chat",
    priority: 10,
    enabled: true,
    model_version: null,
    context_window: 128000,
    max_output_tokens: 8192,
  },
];

const GATEWAY_STATUS = {
  registry_loaded: true,
  endpoint_count: 1,
  content_hash: "hash-fixture",
  loaded_at: NOW,
  db_sampled_at: NOW,
  db_endpoint_count: 1,
  db_content_hash: "hash-fixture",
  in_sync: true,
  db_error: null,
  diagnostics: [],
};
const GATEWAY_VERSION = {
  version: "1.6.4",
  build_commit: "abcdef1234567",
  started_at: NOW,
  uptime_seconds: 3600,
};
const GATEWAY_CIRCUITS = { config: {}, circuits: [] };
const GATEWAY_CONFIG = { items: [], credential_refs: [{ name: "DEEPSEEK_API_KEY", configured: true }] };

const CHANGES_API = {
  changes: [
    {
      change_id: "chg-1",
      ts: NOW,
      actor: "root",
      source_ip: null,
      reason: "样例变更",
      result: "applied",
      ops: [{ op: "provider.disable", id: "deepseek-main" }],
      category: "config",
    },
  ],
};

const TRACKING_OVERVIEW = {
  sampled_at: NOW,
  pending: { total: 0, by_type: {} },
  latest_proposals: [],
  last_run: null,
};

const USAGE_SUMMARY = {
  window_hours: 24,
  window_days: 1,
  from_day: TODAY,
  to_day: TODAY,
  sampled_at: NOW,
  last_event_at: NOW,
  total: 12,
  failed: 1,
  rejected: 2,
  tokens_in: 100,
  tokens_out: 50,
  cached_tokens: 10,
  not_captured: 0,
  by_status: { "200": 9, "429": 2, "500": 1 },
  by_endpoint: [],
  timezone_offset_minutes: 0,
  timezone_label: "UTC",
};

const USAGE_WINDOW = {
  sampled_at: NOW,
  hours: 24,
  total: USAGE_SUMMARY.total,
  failed: USAGE_SUMMARY.failed,
  rejected: USAGE_SUMMARY.rejected,
  by_status: USAGE_SUMMARY.by_status,
};

const USAGE_AGGREGATE = {
  sampled_at: NOW,
  from_day: TODAY,
  to_day: TODAY,
  window_days: 1,
  group_by: ["org"],
  filters: {},
  rows: [
    {
      label: "org-a",
      group: { org: "org-a" },
      calls: 10,
      failed: 0,
      rejected: 0,
      tokens_in: 100,
      tokens_out: 50,
      cached_tokens: 0,
      not_captured: 0,
      last_event_at: NOW,
    },
    {
      label: "org-b",
      group: { org: "org-b" },
      calls: 2,
      failed: 1,
      rejected: 1,
      tokens_in: 5,
      tokens_out: 2,
      cached_tokens: 0,
      not_captured: 0,
      last_event_at: NOW,
    },
  ],
  totals: { calls: 12, failed: 1, rejected: 1, tokens_in: 105, tokens_out: 52, cached_tokens: 0, not_captured: 0 },
  total_groups: 2,
  limit: 50,
  truncated: false,
  timezone_offset_minutes: 0,
  timezone_label: "UTC",
};

const USAGE_SPEND = {
  sampled_at: NOW,
  from_day: TODAY,
  to_day: TODAY,
  window_days: 1,
  group_by: "agent",
  rows: [{ id: "agent-1", calls: 5, tokens: 60, spent_micros: 1500000, unpriced_tokens: 0 }],
  totals: { calls: 12, tokens: 105, spent_micros: 1500000, unpriced_tokens: 0 },
  total_groups: 1,
  limit: 10,
  truncated: false,
  timezone_offset_minutes: 0,
  timezone_label: "UTC",
};

const USAGE_UNPRICED = {
  sampled_at: NOW,
  from_day: TODAY,
  to_day: TODAY,
  window_days: 1,
  group_by: "model",
  reason: null,
  rows: [],
  totals: {
    calls: 0,
    tokens: 0,
    unpriced_calls: 0,
    unpriced_tokens: 0,
    unpriced_ratio: null,
    by_reason: { missing_price: 0, missing_tokens: 0, missing_endpoint: 0 },
  },
  total_groups: 0,
  limit: 20,
  truncated: false,
  timezone_offset_minutes: 0,
  timezone_label: "UTC",
};

const QUOTAS_PAYLOAD = {
  sampled_at: NOW,
  note: "配额说明样本",
  policies: [
    {
      scope_kind: "org",
      scope_id: "org-a",
      period: "month",
      max_amount_micros: 10000000,
      max_tokens: 1000,
      max_requests: 100,
      rpm: 60,
      tpm: null,
      concurrency: null,
      limit_mode: "soft",
      overage_action: "alert",
      reason: "",
      usage: { requests: 40, tokens: 500, spent_micros: 1500000, unpriced_tokens: 0 },
      used_percent: 90,
      remaining: { requests: 60, tokens: 500, spent_micros: 8500000 },
    },
    {
      scope_kind: "project",
      scope_id: "proj-b",
      period: "month",
      max_amount_micros: null,
      max_tokens: null,
      max_requests: 100,
      rpm: null,
      tpm: null,
      concurrency: null,
      limit_mode: "hard",
      overage_action: "reject",
      reason: "",
      usage: { requests: 10, tokens: 10, spent_micros: 0, unpriced_tokens: 0 },
      used_percent: 10,
      remaining: { requests: 90, tokens: null, spent_micros: null },
    },
  ],
};

const MODEL_GROUPS = { sampled_at: NOW, model_groups: [], organizations: [] };
const ROUTING_POLICY = {
  sampled_at: NOW,
  available: true,
  routing: { failover_enabled: true, allow_cross_provider: false, candidate_order: [] },
  timing: { connect_timeout_ms: 1000, headers_timeout_ms: 2000, max_retries: 1 },
  circuit: { failure_threshold: 5, open_cooldown_ms: 30000, half_open_successes: 2, half_open_permits: 1 },
  endpoints: [],
};

const CREDIT_PACKS = { sampled_at: NOW, packs: [] };
const CREDIT_LEDGER = {
  sampled_at: NOW,
  entries: [
    {
      id: 1,
      provider_id: "deepseek",
      wallet_id: "default",
      block_id: "blk-1",
      entry_type: "topup",
      source_kind: "manual",
      credits: 39500,
      currency: "CNY",
      scope_json: {},
      created_at: NOW,
      note: "样本",
    },
  ],
  balances: [{ provider_id: "deepseek", wallet_id: "default", available_credits: 39500, expired_credits: 0 }],
};

const SUBSCRIPTION_ROWS = [
  {
    id: "sub-single-zhipu",
    provider_id: "zhipu",
    plan_id: "plan-zhipu",
    plan_version: 1,
    provider_account_ref: "acct-zhipu",
    starts_at: NOW,
    ends_at: null,
    paid_amount_micros: 5000000,
    currency: "CNY",
    auto_renew: true,
    status: "active",
    plan_name: "智谱 Coding Plan 月付",
    plan_tier: "Pro",
    product_line: "coding",
    price_json: {},
    quotas_json: {},
    credit_charge_json: {},
    allowed_models: ["glm-4.5"],
    provider_name: "智谱",
    bindings: [{ scope_kind: "provider_id", scope_value: "zhipu-plan" }],
    effective_state: "active",
  },
  {
    id: "sub-multi",
    provider_id: "zhipu",
    plan_id: "plan-zhipu",
    plan_version: 1,
    provider_account_ref: "acct-multi",
    starts_at: NOW,
    ends_at: null,
    paid_amount_micros: 5000000,
    currency: "CNY",
    auto_renew: true,
    status: "active",
    plan_name: "多绑定额度样本",
    plan_tier: "Max",
    product_line: "coding",
    price_json: {},
    quotas_json: {},
    credit_charge_json: {},
    allowed_models: [],
    provider_name: "智谱",
    bindings: [
      { scope_kind: "provider_id", scope_value: "zhipu-plan" },
      { scope_kind: "provider_id", scope_value: "zhipu-plan" },
      { scope_kind: "provider_id", scope_value: "deepseek-main" },
      { scope_kind: "provider_id", scope_value: "moonshot-fail" },
      { scope_kind: "provider_id", scope_value: "minmax-never" },
      { scope_kind: "endpoint_id", scope_value: "ds-ep1" },
    ],
    effective_state: "active",
  },
  {
    id: "sub-unsupported",
    provider_id: "openai",
    plan_id: "plan-openai",
    plan_version: 1,
    starts_at: NOW,
    ends_at: null,
    paid_amount_micros: 1000000,
    currency: "USD",
    auto_renew: false,
    status: "active",
    plan_name: "OpenAI 不支持样本",
    plan_tier: "Plus",
    product_line: "coding",
    price_json: {},
    quotas_json: {},
    credit_charge_json: {},
    allowed_models: [],
    provider_name: "OpenAI",
    bindings: [{ scope_kind: "provider_id", scope_value: "openai-main" }],
    effective_state: "active",
  },
  {
    id: "sub-never",
    provider_id: "minimax",
    plan_id: "plan-minimax",
    plan_version: 1,
    starts_at: NOW,
    ends_at: null,
    paid_amount_micros: 2000000,
    currency: "CNY",
    auto_renew: true,
    status: "active",
    plan_name: "MiniMax 未查询样本",
    plan_tier: "M",
    product_line: "coding",
    price_json: {},
    quotas_json: {},
    credit_charge_json: {},
    allowed_models: [],
    provider_name: "MiniMax",
    bindings: [{ scope_kind: "provider_id", scope_value: "minmax-never" }],
    effective_state: "active",
  },
  {
    id: "sub-no-quota",
    provider_id: "deepseek",
    plan_id: "plan-deepseek",
    plan_version: 1,
    starts_at: NOW,
    ends_at: null,
    paid_amount_micros: 3000000,
    currency: "CNY",
    auto_renew: true,
    status: "active",
    plan_name: "DeepSeek 无套餐额度样本",
    plan_tier: "标准",
    product_line: "coding",
    price_json: {},
    quotas_json: {},
    credit_charge_json: {},
    allowed_models: [],
    provider_name: "DeepSeek",
    bindings: [{ scope_kind: "provider_id", scope_value: "deepseek-main" }],
    effective_state: "active",
  },
  {
    id: "sub-error",
    provider_id: "moonshot",
    plan_id: "plan-moonshot",
    plan_version: 1,
    starts_at: NOW,
    ends_at: null,
    paid_amount_micros: 4000000,
    currency: "CNY",
    auto_renew: true,
    status: "active",
    plan_name: "Moonshot 失败样本",
    plan_tier: "Pro",
    product_line: "coding",
    price_json: {},
    quotas_json: {},
    credit_charge_json: {},
    allowed_models: [],
    provider_name: "Moonshot",
    bindings: [{ scope_kind: "provider_id", scope_value: "moonshot-fail" }],
    effective_state: "active",
  },
];

function balanceEntriesFixture() {
  return [
    {
      provider_id: "deepseek-main",
      provider_name: "DeepSeek 主号",
      preset_id: "deepseek",
      enabled: true,
      support: "supported",
      unsupported_reason: null,
      latest: {
        status: "ok",
        fetched_at: FETCHED_AT,
        error_code: null,
        balance: {
          items: [
            {
              type: "wallet",
              currency: "CNY",
              remaining: "12.34",
              total: "20.00",
              granted: "2.34",
              topped_up: "10.00",
            },
          ],
        },
        quota: { pools: [] },
      },
      last_success_at: FETCHED_AT,
    },
    {
      provider_id: "deepseek-zero",
      provider_name: "DeepSeek 备用",
      preset_id: "deepseek",
      enabled: true,
      support: "supported",
      unsupported_reason: null,
      latest: {
        status: "ok",
        fetched_at: FETCHED_AT,
        error_code: null,
        balance: { items: [{ type: "wallet", currency: "CNY", remaining: "0.00", total: "5.00" }] },
        quota: { pools: [] },
      },
      last_success_at: FETCHED_AT,
    },
    {
      provider_id: "deepseek-zero2",
      provider_name: "DeepSeek 零余额 2",
      preset_id: "deepseek",
      enabled: true,
      support: "supported",
      unsupported_reason: null,
      latest: {
        status: "ok",
        fetched_at: FETCHED_AT,
        error_code: null,
        balance: { items: [{ type: "wallet", currency: "CNY", remaining: "0.00", total: "5.00" }] },
        quota: { pools: [] },
      },
      last_success_at: FETCHED_AT,
    },
    {
      provider_id: "minmax-never",
      provider_name: "MiniMax M Plan",
      preset_id: "minimax-coding",
      enabled: true,
      support: "supported",
      unsupported_reason: null,
      latest: null,
      last_success_at: null,
    },
    {
      provider_id: "moonshot-fail",
      provider_name: "Moonshot 失败样本",
      preset_id: "moonshot",
      enabled: true,
      support: "experimental",
      unsupported_reason: null,
      latest: {
        status: "error",
        fetched_at: FETCHED_AT,
        error_code: "balance_timeout",
        balance: { items: [] },
        quota: { pools: [] },
      },
      last_success_at: LAST_OK,
    },
    {
      provider_id: "moonshot-fail2",
      provider_name: "Moonshot 失败样本 2",
      preset_id: "moonshot",
      enabled: true,
      support: "experimental",
      unsupported_reason: null,
      latest: {
        status: "error",
        fetched_at: FETCHED_AT,
        error_code: "balance_timeout",
        balance: { items: [] },
        quota: { pools: [] },
      },
      last_success_at: LAST_OK,
    },
    {
      provider_id: "openai-main",
      provider_name: "OpenAI 主号",
      preset_id: "openai",
      enabled: true,
      support: "unsupported",
      unsupported_reason: "requires_admin_key",
      latest: null,
      last_success_at: null,
    },
    {
      provider_id: "zhipu-plan",
      provider_name: "智谱 Coding Plan",
      preset_id: "zhipu-coding",
      enabled: true,
      support: "experimental",
      unsupported_reason: null,
      latest: {
        status: "ok",
        fetched_at: FETCHED_AT,
        error_code: null,
        balance: { items: [] },
        quota: {
          pools: [
            {
              id: "tokens_5h",
              window: "5h",
              unit: "%",
              limit: 100,
              used: 85,
              remaining: 15,
              reset_at: RESET_5H,
            },
            {
              id: "tokens_week",
              window: "weekly",
              unit: "%",
              limit: 100,
              used: 60,
              remaining: 40,
              reset_at: RESET_WEEK,
            },
          ],
        },
      },
      last_success_at: FETCHED_AT,
    },
    {
      provider_id: "zhipu-plan2",
      provider_name: "智谱 Coding Plan 2",
      preset_id: "zhipu-coding",
      enabled: true,
      support: "experimental",
      unsupported_reason: null,
      latest: {
        status: "ok",
        fetched_at: FETCHED_AT,
        error_code: null,
        balance: { items: [] },
        quota: {
          pools: [
            {
              id: "tokens_5h",
              window: "5h",
              unit: "%",
              limit: 100,
              used: 90,
              remaining: 10,
              reset_at: RESET_5H,
            },
          ],
        },
      },
      last_success_at: FETCHED_AT,
    },
  ];
}
const ALL_LATEST = balanceEntriesFixture();
const NEVER_LATEST = ALL_LATEST.filter((item) => item.provider_id === "minmax-never" || item.provider_id === "openai-main");
const STALE_FETCHED_AT = iso(10 * 60e3);
const STALE_LATEST = ALL_LATEST.map((item) =>
  item.latest ? { ...item, latest: { ...item.latest, fetched_at: STALE_FETCHED_AT } } : item,
);
const AUTO_REFRESHED_LATEST = ALL_LATEST.map((item) =>
  item.provider_id === "deepseek-main"
    ? {
        ...item,
        latest: {
          ...item.latest,
          fetched_at: FETCHED_AT,
          balance: {
            items: [{ type: "wallet", currency: "CNY", remaining: "88.88", total: "100.00" }],
          },
        },
        last_success_at: FETCHED_AT,
      }
    : item,
);

// 每次响应时重新生成时间戳，避免回归脚本运行较久后“新鲜快照”跨过 5 分钟阈值。
function freshLatestEntries(entries = ALL_LATEST) {
  const fetched = iso(0);
  return entries.map((item) =>
    item.latest ? { ...item, latest: { ...item.latest, fetched_at: fetched } } : item,
  );
}

function balanceOk(providerId, options = {}) {
  return {
    ok: true,
    provider_id: providerId,
    provider_name: providerNameOf(providerId),
    enabled: true,
    status: "ok",
    adapter: options.adapter ?? "deepseek_balance",
    parser_version: 1,
    experimental: options.experimental === true,
    fetched_at: options.fetchedAt ?? FETCHED_AT,
    cached: options.cached === true,
    balance: { items: options.balanceItems ?? [] },
    quota: { pools: options.pools ?? [] },
    reason: null,
    error: null,
    upstream_status: null,
    history_recorded: options.cached !== true,
    ...(options.extra ?? {}),
  };
}

const LEAK_EXTRA = {
  api_key: LEAK_MARKERS[0],
  upstream_url: "https://" + LEAK_MARKERS[1],
  raw_response: LEAK_MARKERS[2],
};

const SINGLE_HANDLERS = {
  "deepseek-main": ({ count }) => ({
    status: 200,
    body: balanceOk("deepseek-main", {
      cached: count > 1,
      fetchedAt: count > 1 ? FETCHED_LATER : FETCHED_AT,
      balanceItems: [
        {
          type: "wallet",
          currency: "CNY",
          remaining: "12.34",
          total: "20.00",
          granted: "2.34",
          topped_up: "10.00",
        },
      ],
      extra: LEAK_EXTRA,
    }),
  }),
  "zhipu-plan": () => ({
    status: 200,
    body: balanceOk("zhipu-plan", {
      experimental: true,
      adapter: "zhipu_coding_quota",
      balanceItems: [],
      pools: [
        {
          id: "tokens_5h",
          window: "5h",
          unit: "%",
          limit: 100,
          used: 30,
          remaining: 70,
          reset_at: RESET_5H,
        },
        {
          id: "tokens_week",
          window: "weekly",
          unit: "%",
          limit: 100,
          used: 60,
          remaining: 40,
          reset_at: RESET_WEEK,
        },
      ],
    }),
  }),
  "openai-main": () => ({
    status: 200,
    body: {
      ok: true,
      provider_id: "openai-main",
      provider_name: "OpenAI 主号",
      enabled: true,
      status: "unsupported",
      reason: "requires_admin_key",
    },
  }),
  "moonshot-fail": ({ count }) => {
    if (count === 1) {
      return {
        status: 502,
        body: { ok: false, error: "balance_timeout", provider_id: "moonshot-fail", enabled: true },
      };
    }
    return {
      status: 200,
      body: balanceOk("moonshot-fail", {
        experimental: true,
        adapter: "moonshot_balance",
        balanceItems: [{ type: "wallet", currency: "CNY", remaining: "7.77", total: "10.00" }],
      }),
    };
  },
};

const BATCH_PAYLOAD = {
  ok: true,
  queried_at: NOW,
  summary: { total: 3, ok: 1, unsupported: 1, error: 1 },
  results: [
    {
      provider_id: "deepseek-main",
      provider_name: "DeepSeek 主号",
      enabled: true,
      ok: true,
      status: "ok",
      adapter: "deepseek_balance",
      parser_version: 1,
      experimental: false,
      fetched_at: FETCHED_AT,
      cached: false,
      balance: {
        items: [
          {
            type: "wallet",
            currency: "CNY",
            remaining: "12.34",
            total: "20.00",
            granted: "2.34",
            topped_up: "10.00",
          },
        ],
      },
      quota: { pools: [] },
      ...LEAK_EXTRA,
    },
    {
      provider_id: "openai-main",
      provider_name: "OpenAI 主号",
      enabled: true,
      ok: true,
      status: "unsupported",
      reason: "requires_admin_key",
    },
    {
      provider_id: "moonshot-fail",
      provider_name: "Moonshot 失败样本",
      enabled: true,
      ok: false,
      status: "error",
      error: "balance_timeout",
    },
  ],
};

function historyPayload(providerId, range) {
  const base = {
    sampled_at: NOW,
    provider_id: providerId,
    range,
    from: iso(90 * 86400e3),
    to: NOW,
    retention: { days: 90, max_per_provider: 2000 },
    truncated: false,
  };
  if (providerId === "minmax-never") {
    return { ...base, snapshots: [], trend: { balance_series: [], quota_series: [] } };
  }
  const count = range === "7d" ? 1 : range === "90d" ? 3 : 2;
  const snapshots = Array.from({ length: count }, (_, index) => {
    const fetched = iso((index + 1) * 86400e3);
    return {
      id: "snap-" + range + "-" + index,
      status: "ok",
      fetched_at: fetched,
      adapter: "deepseek_balance",
      error_code: null,
      balance: {
        items: [
          {
            type: "wallet",
            currency: "CNY",
            remaining: String(20 - index * 2) + ".00",
            total: "20.00",
          },
        ],
      },
      quota: { pools: [] },
    };
  });
  const points = [...snapshots]
    .reverse()
    .map((snapshot) => ({
      fetched_at: snapshot.fetched_at,
      remaining: snapshot.balance.items[0].remaining,
      total: "20.00",
    }));
  return {
    ...base,
    snapshots,
    trend: {
      balance_series: [{ currency: "CNY", type: "wallet", points }],
      quota_series: [],
    },
  };
}

function setupRegistry() {
  const rows = PROVIDER_META.map(
    (item) =>
      "INSERT INTO providers (id, name, type, enabled) VALUES (" +
      sqlQuote(item.id) +
      "," +
      sqlQuote(item.name) +
      "," +
      sqlQuote(item.type) +
      ",1);",
  ).join("\n");
  const sql = [
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT, enabled INTEGER NOT NULL DEFAULT 1);",
    rows,
  ].join("\n");
  execFileSync("sqlite3", [REGISTRY_DB, sql]);
}

function sqlQuote(value) {
  return "'" + String(value).replace(/'/g, "''") + "'";
}

function startServer() {
  const child = spawn(PYTHON, ["-m", "uvicorn", "server.main:app", "--port", String(PORT)], {
    cwd: ROOT,
    stdio: ["ignore", logFd, logFd],
    env: {
      ...process.env,
      SESSION_IDLE_TTL_SECONDS: "",
      SESSION_MAX_TTL_SECONDS: "",
      MAX_SESSIONS_PER_ACCOUNT: "10",
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: unreachableUrl(),
      GATEWAY_BIN: "",
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: "",
      GATEWAY_USAGE_SQLITE_PATH: "",
    },
  });
  children.push(child);
  return child;
}

async function waitHealth() {
  for (let i = 0; i < 300; i++) {
    try {
      const r = await fetch(BASE + "/api/health");
      if (r.ok && (await r.json()).admin_db_ready === true) return;
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来：" + BASE);
}

function bootstrap(args, input) {
  const res = spawnSync(PYTHON, ["-m", "server.bootstrap_admin", ...args], {
    cwd: ROOT,
    encoding: "utf8",
    input,
  });
  if (res.status !== 0) throw new Error("bootstrap_admin 失败：" + (res.stderr || "").trim());
  return JSON.parse(res.stdout.trim());
}

class Client {
  constructor() {
    this.cookie = "";
  }
  async req(method, p, body, extraHeaders = {}) {
    const headers = { Accept: "application/json", ...extraHeaders };
    if (this.cookie) headers.Cookie = this.cookie;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const res = await fetch(BASE + p, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const setCookies =
      typeof res.headers.getSetCookie === "function"
        ? res.headers.getSetCookie()
        : [res.headers.get("set-cookie")].filter(Boolean);
    for (const h of setCookies) {
      const m = /agw_session=([^;]*)/.exec(h);
      if (m) {
        if (m[1]) {
          this.cookie = "agw_session=" + m[1];
          if (!sessionSecrets.includes(m[1])) sessionSecrets.push(m[1]);
        } else {
          this.cookie = "";
        }
      }
    }
    const text = await res.text();
    let json = null;
    try {
      json = text ? JSON.parse(text) : null;
    } catch {}
    return { status: res.status, json, text, headers: res.headers };
  }
}

async function loginClient(client, username, password) {
  const r = await client.req("POST", "/api/auth/login", { username, password });
  if (r.status !== 200) throw new Error("登录失败：" + username + " status=" + r.status);
  return r;
}

async function createAccount(admin, loginName, kind, role) {
  const body = { login_name: loginName, kind, display_name: loginName };
  if (role !== undefined) body.role = role;
  const r = await requestWithConfirm(admin, "account_create", loginName, body, "/api/auth/accounts", body);
  if (r.status !== 200) throw new Error("创建账号失败：" + loginName + " " + r.text);
  secrets.push(r.json.invite.token);
  return { account: r.json.account, token: r.json.invite.token };
}

async function activate(token, password) {
  const c = new Client();
  const r = await c.req("POST", "/api/auth/invite/accept", { token, password });
  if (r.status !== 200 || r.json.activated !== true) throw new Error("激活失败：" + r.status);
}

const passed = [];
function ok(id, label, condition) {
  if (!condition) throw new Error("[" + id + "] 断言失败：" + label);
  const entry = id + " " + label;
  if (!passed.includes(entry)) passed.push(entry);
}

function createApiState() {
  const state = {
    requests: [],
    unknown: [],
    latest: { mode: "fixture" },
    staleRefreshed: false,
    singleCounts: {},
    batchCount: 0,
  };
  state.reset = () => {
    state.requests.length = 0;
    state.unknown.length = 0;
    state.staleRefreshed = false;
    state.singleCounts = {};
    state.batchCount = 0;
  };
  return state;
}

const latestCount = (state) =>
  state.requests.filter((r) => r.method === "GET" && r.path === "/api/providers/balances/latest").length;
const singleRequests = (state) =>
  state.requests.filter((r) => r.method === "POST" && /^\/api\/providers\/[^/]+\/balance$/.test(r.path));
const batchRequests = (state) =>
  state.requests.filter((r) => r.method === "POST" && r.path === "/api/providers/balances/query");
const upstreamTriggers = (state) =>
  state.requests.filter((r) => {
    if (r.path === "/api/providers/balances/latest") return false;
    if (r.method === "GET" && /^\/api\/providers\/[^/]+\/balance\/history$/.test(r.path)) return false;
    return r.path.includes("/balance") || r.path.includes("/admin/");
  });
const onlyNeverAutoBatch = (state) => {
  const reqs = batchRequests(state);
  if (reqs.length !== 1) return false;
  const body = JSON.parse(reqs[0].postData || "{}");
  return (
    body.refresh === false &&
    JSON.stringify(body.provider_ids) === JSON.stringify(["minmax-never"]) &&
    singleRequests(state).length === 0 &&
    latestCount(state) >= 2
  );
};

async function installRoutes(page, state, options = {}) {
  const fulfillJson = (route, status, body) =>
    route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const pathname = url.pathname;
    const method = req.method();
    const postData = req.postData() ?? "";
    state.requests.push({ method, path: pathname, search: url.search, postData });

    if (pathname.startsWith("/api/auth/")) {
      if (options.stripProviderBalance && pathname === "/api/auth/session" && method === "GET") {
        const resp = await route.fetch();
        let data = null;
        try {
          data = await resp.json();
        } catch {}
        if (data && data.permissions && Array.isArray(data.permissions.actions)) {
          data.permissions.actions = data.permissions.actions.filter((a) => a !== "provider_balance.read");
        }
        await route.fulfill({ response: resp, json: data });
        return;
      }
      await route.continue();
      return;
    }

    if (pathname === "/api/gateway/status") return fulfillJson(route, 200, GATEWAY_STATUS);
    if (pathname === "/api/gateway/version") return fulfillJson(route, 200, GATEWAY_VERSION);
    if (pathname === "/api/gateway/circuits") return fulfillJson(route, 200, GATEWAY_CIRCUITS);
    if (pathname === "/api/gateway/config") return fulfillJson(route, 200, GATEWAY_CONFIG);

    if (pathname === "/api/providers/balances/latest" && method === "GET") {
      const selectedIds = (url.searchParams.get("provider_ids") || "")
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean);
      const filterProviders = (entries) => {
        if (selectedIds.length === 0) return entries;
        const wanted = new Set(selectedIds);
        return entries.filter((item) => wanted.has(item.provider_id));
      };
      if (state.latest.mode === "error") {
        return fulfillJson(route, 500, { ok: false, error: "balance_history_not_ready" });
      }
      if (state.latest.mode === "empty") {
        return fulfillJson(route, 200, { sampled_at: NOW, providers: [] });
      }
      if (state.latest.mode === "never") {
        return fulfillJson(route, 200, { sampled_at: NOW, providers: filterProviders(NEVER_LATEST) });
      }
      if (state.latest.mode === "stale") {
        return fulfillJson(route, 200, {
          sampled_at: NOW,
          providers: filterProviders(state.staleRefreshed ? freshLatestEntries(AUTO_REFRESHED_LATEST) : STALE_LATEST),
        });
      }
      return fulfillJson(route, 200, { sampled_at: NOW, providers: filterProviders(freshLatestEntries()) });
    }

    if (pathname === "/api/providers/balances/query" && method === "POST") {
      state.batchCount += 1;
      if (state.latest.mode === "stale") state.staleRefreshed = true;
      const body = JSON.parse(postData || "{}");
      const ids = Array.isArray(body.provider_ids) ? body.provider_ids : null;
      if (!ids) return fulfillJson(route, 200, BATCH_PAYLOAD);
      const wanted = new Set(ids);
      const results = BATCH_PAYLOAD.results.filter((item) => wanted.has(item.provider_id));
      const summary = {
        total: results.length,
        ok: results.filter((item) => item.status === "ok").length,
        unsupported: results.filter((item) => item.status === "unsupported").length,
        error: results.filter((item) => item.status === "error").length,
      };
      return fulfillJson(route, 200, { ...BATCH_PAYLOAD, summary, results });
    }

    const historyMatch = /^\/api\/providers\/([^/]+)\/balance\/history$/.exec(pathname);
    if (historyMatch && method === "GET") {
      const providerId = decodeURIComponent(historyMatch[1]);
      const range = url.searchParams.get("range") || "30d";
      return fulfillJson(route, 200, historyPayload(providerId, range));
    }

    const singleMatch = /^\/api\/providers\/([^/]+)\/balance$/.exec(pathname);
    if (singleMatch && method === "POST") {
      const providerId = decodeURIComponent(singleMatch[1]);
      state.singleCounts[providerId] = (state.singleCounts[providerId] ?? 0) + 1;
      const handler = SINGLE_HANDLERS[providerId];
      const result = handler
        ? handler({ count: state.singleCounts[providerId], body: postData })
        : {
            status: 200,
            body: {
              ok: true,
              status: "unsupported",
              reason: "no_adapter",
              provider_id: providerId,
              enabled: true,
            },
          };
      return fulfillJson(route, result.status ?? 200, result.body);
    }

    if (pathname === "/api/providers" && method === "GET") {
      return fulfillJson(route, 200, { providers: PROVIDERS_API });
    }
    if (pathname === "/api/endpoints" && method === "GET") {
      return fulfillJson(route, 200, { sampled_at: NOW, endpoints: ENDPOINTS_API });
    }
    if (pathname === "/api/presets" && method === "GET") {
      return fulfillJson(route, 200, { presets: PRESETS_API });
    }
    if (pathname === "/api/keys" && method === "GET") {
      return fulfillJson(route, 200, { sampled_at: NOW, keys: [] });
    }
    if (pathname === "/api/usage/summary/window" && method === "GET") {
      return fulfillJson(route, 200, USAGE_WINDOW);
    }
    if (pathname === "/api/usage/summary" && method === "GET") {
      return fulfillJson(route, 200, USAGE_SUMMARY);
    }
    if (pathname === "/api/usage/aggregate" && method === "GET") {
      return fulfillJson(route, 200, USAGE_AGGREGATE);
    }
    if (pathname === "/api/usage/spend" && method === "GET") {
      return fulfillJson(route, 200, USAGE_SPEND);
    }
    if (pathname === "/api/usage/unpriced" && method === "GET") {
      return fulfillJson(route, 200, USAGE_UNPRICED);
    }
    if (pathname === "/api/changes" && method === "GET") {
      return fulfillJson(route, 200, CHANGES_API);
    }
    if (pathname === "/api/tracking/overview" && method === "GET") {
      return fulfillJson(route, 200, TRACKING_OVERVIEW);
    }
    if (pathname === "/api/quotas" && method === "GET") {
      return fulfillJson(route, 200, QUOTAS_PAYLOAD);
    }
    if (pathname === "/api/model-groups" && method === "GET") {
      return fulfillJson(route, 200, MODEL_GROUPS);
    }
    if (pathname === "/api/routing-policy" && method === "GET") {
      return fulfillJson(route, 200, ROUTING_POLICY);
    }
    if (pathname === "/api/pricing/subscription-templates" && method === "GET") {
      return fulfillJson(route, 200, { template_version: "v1", templates: [] });
    }
    if (pathname === "/api/subscriptions" && method === "GET") {
      return fulfillJson(route, 200, { sampled_at: NOW, subscriptions: SUBSCRIPTION_ROWS });
    }
    if (pathname === "/api/pricing/plans" && method === "GET") {
      return fulfillJson(route, 200, { sampled_at: NOW, plans: [] });
    }
    if (pathname === "/api/pricing/credit-packs" && method === "GET") {
      return fulfillJson(route, 200, CREDIT_PACKS);
    }
    if (pathname === "/api/pricing/ledger" && method === "GET") {
      return fulfillJson(route, 200, CREDIT_LEDGER);
    }
    if (pathname.startsWith("/api/pricing/official-drafts") && method === "GET") {
      return fulfillJson(route, 200, { sampled_at: NOW, drafts: [] });
    }
    if (pathname === "/api/system/usage-timezone" && method === "GET") {
      return fulfillJson(route, 200, {
        key: "usage.day_offset",
        offset_minutes: 0,
        label: "UTC",
        usage_db_configured: true,
        rebuild_required: false,
      });
    }
    if (pathname === "/api/mcp-policy" && method === "GET") {
      return fulfillJson(route, 200, {
        sampled_at: NOW,
        policy: {
          allowed_origins: [],
          max_tool_rounds: 8,
          request_timeout_ms: 15000,
          max_retries: 1,
          failure_threshold: 5,
          open_cooldown_ms: 30000,
          half_open_successes: 2,
          half_open_permits: 1,
        },
        defaults: {
          allowed_origins: [],
          max_tool_rounds: 8,
          request_timeout_ms: 15000,
          max_retries: 1,
          failure_threshold: 5,
          open_cooldown_ms: 30000,
          half_open_successes: 2,
          half_open_permits: 1,
        },
        credentials: [],
      });
    }
    if (pathname === "/api/chat/info" && method === "GET") {
      return fulfillJson(route, 200, {
        configured: false,
        model: "",
        base_url_host: "",
        tools: [],
        max_tool_rounds: 0,
        history_limit: 0,
      });
    }
    if (pathname.startsWith("/api/chat/conversation/") && method === "GET") {
      return fulfillJson(route, 200, { messages: [] });
    }

    state.unknown.push(method + " " + pathname);
    return fulfillJson(route, 200, {});
  });
}

async function closeAgentSheet(page) {
  for (let i = 0; i < 4; i++) {
    const sheet = page.locator('[data-slot="sheet-content"]');
    if ((await sheet.count()) === 0) return;
    const close = sheet.locator('[data-slot="sheet-close"]').first();
    if ((await close.count()) > 0) {
      await close.click({ force: true }).catch(() => {});
    } else {
      await page.keyboard.press("Escape");
    }
    await page.waitForTimeout(300);
  }
}

async function loginUI(browser, username, password, options = {}) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await ctx.newPage();
  const state = createApiState();
  await installRoutes(page, state, options);
  await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
  await page.locator("#username").waitFor({ timeout: 15000 });
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(password);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await page.locator("#username").waitFor({ state: "detached", timeout: 15000 });
  await page.waitForTimeout(700);
  await closeAgentSheet(page);
  await page.waitForTimeout(300);
  await closeAgentSheet(page);
  return { ctx, page, state };
}

const bodyText = (page) => page.evaluate(() => document.body.innerText);

async function leakCheck(page, id, label) {
  const html = await page.evaluate(() => document.documentElement.innerHTML);
  for (const marker of LEAK_MARKERS) {
    ok(id, label + " DOM 不含泄露标记 " + marker, !html.includes(marker));
  }
}

async function overflowCheck(page, id, label) {
  const original = page.viewportSize() ?? { width: 1440, height: 900 };
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(400);
  const info = await page.evaluate(() => {
    const main = document.querySelector("main");
    const scroller = main ? main.querySelector(":scope > div.overflow-auto") : null;
    return {
      docSW: document.documentElement.scrollWidth,
      docCW: document.documentElement.clientWidth,
      bodySW: document.body.scrollWidth,
      innerW: window.innerWidth,
      mainSW: main ? main.scrollWidth : 0,
      mainCW: main ? main.clientWidth : 0,
      scrollSW: scroller ? scroller.scrollWidth : 0,
      scrollCW: scroller ? scroller.clientWidth : 0,
    };
  });
  await page.setViewportSize(original);
  await page.waitForTimeout(300);
  ok(
    id,
    label + " 1280 无横向溢出 " + JSON.stringify(info),
    info.docSW <= info.docCW + 1 &&
      info.bodySW <= info.innerW + 1 &&
      info.mainSW <= info.mainCW + 1 &&
      info.scrollSW <= info.scrollCW + 1,
  );
}

let browser;
let failure = null;
try {
  setupRegistry();
  startServer();
  await waitHealth();

  bootstrap(
    ["--db", ADMIN_DB, "--login-name", "root", "--display-name", "平台超管", "--password-stdin"],
    P_ROOT + "\n",
  );
  const admin = new Client();
  await loginClient(admin, "root", P_ROOT);
  const costRec = await createAccount(admin, "pb-cost", "internal", "cost_admin");
  const viewerRec = await createAccount(admin, "pb-viewer", "internal", "internal_readonly");
  const extRec = await createAccount(admin, "pb-ext", "external");
  await activate(costRec.token, P_COST);
  await activate(viewerRec.token, P_VIEWER);
  await activate(extRec.token, P_EXT);
  const cost = new Client();
  const viewer = new Client();
  const ext = new Client();
  await loginClient(cost, "pb-cost", P_COST);
  await loginClient(viewer, "pb-viewer", P_VIEWER);
  await loginClient(ext, "pb-ext", P_EXT);

  // ── 0. 真实接口权限与只读行为（成本管理员 / 内部只读可用；外部 403）──
  let r = await cost.req("GET", "/api/providers/balances/latest");
  ok(
    "UT-E2E-11",
    "成本管理员可读最新摘要接口且 no-store",
    r.status === 200 && r.headers.get("cache-control") === "no-store" && Array.isArray(r.json.providers),
  );
  r = await cost.req("GET", "/api/providers/deepseek-main/balance/history?range=7d&limit=10");
  ok(
    "UT-E2E-11",
    "成本管理员可读历史接口",
    r.status === 200 && r.headers.get("cache-control") === "no-store" && Array.isArray(r.json.snapshots),
  );
  r = await cost.req("POST", "/api/providers/deepseek-main/balance", { refresh: false });
  ok(
    "UT-E2E-11",
    "成本管理员可调用单查（网关不可达时降级为不支持）",
    r.status === 200 && r.json.status === "unsupported" && r.json.reason === "presets_unavailable",
  );
  r = await cost.req("POST", "/api/providers/balances/query", { provider_ids: ["deepseek-main"], refresh: false });
  ok(
    "UT-E2E-11",
    "成本管理员可调用批量查询",
    r.status === 200 && r.json.summary?.total === 1 && r.json.summary?.unsupported === 1,
  );
  r = await viewer.req("GET", "/api/providers/balances/latest");
  ok("UT-E2E-12", "内部只读可读最新摘要接口", r.status === 200 && Array.isArray(r.json.providers));
  for (const [method, pathname, body] of [
    ["GET", "/api/providers/balances/latest", undefined],
    ["GET", "/api/providers/deepseek-main/balance/history", undefined],
    ["POST", "/api/providers/deepseek-main/balance", {}],
    ["POST", "/api/providers/balances/query", {}],
  ]) {
    r = await ext.req(method, pathname, body);
    ok(
      "UT-E2E-13",
      "外部账号接口 403：" + method + " " + pathname,
      r.status === 403 && r.json.action === "provider_balance.read",
    );
  }

  browser = await chromium.launch({ channel: "chrome" });

  // ── A. 成本管理员：全流程与现有面板 ─────────────────────────────
  const costUI = await loginUI(browser, "pb-cost", P_COST);
  const page = costUI.page;
  const state = costUI.state;

  // A1. 概览面板
  state.reset();
  await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-overview-counts"]').waitFor({ timeout: 15000 });
  await page.waitForTimeout(300);
  let text = await bodyText(page);
  ok(
    "UT-E2E-15",
    "概览汇总计数",
    text.includes("已查询 7 · 余额不足 2 · 额度 ≥80% 2 · 失败 2"),
  );
  const attention = await page
    .locator('[data-testid="provider-balance-attention-row"]')
    .evaluateAll((els) =>
      els.map((el) => ({ id: el.getAttribute("data-provider-id"), reason: el.getAttribute("data-reason") })),
    );
  ok(
    "UT-E2E-15",
    "概览需关注项最多 5 条并按严重度排序",
    attention.length === 5 &&
      attention[0].reason === "error" &&
      attention[1].reason === "error" &&
      attention[2].reason === "zero_balance" &&
      attention[3].reason === "zero_balance" &&
      attention[4].reason === "quota_high",
  );
  ok("UT-E2E-15", "概览关注项折叠提示", text.includes("另有 1 项需关注"));
  ok(
    "UT-E2E-15",
    "概览面板链接到接入方",
    (await page.locator('[data-testid="provider-balance-overview-link"]').getAttribute("href")) === "/providers",
  );
  ok("UT-E2E-15", "概览其他区块照常渲染", text.includes("近 24 小时状态码分布") && text.includes("最近变更") && text.includes("快捷入口"));
  await waitUntil(() => onlyNeverAutoBatch(state), 10000);
  ok(
    "UT-E2E-22",
    "概览只对缺失快照的支持类接入方自动刷新，不手动触发单查",
    onlyNeverAutoBatch(state),
  );
  await overflowCheck(page, "UT-E2E-14", "概览");
  await leakCheck(page, "UT-E2E-14", "概览");

  // 概览空态与失败隔离
  state.latest.mode = "never";
  state.reset();
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-overview-empty"]').waitFor({ timeout: 15000 });
  text = await bodyText(page);
  ok("UT-E2E-15", "概览未查询空态文案", text.includes("还没有查询过上游余额"));
  state.latest.mode = "empty";
  state.reset();
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-overview-empty"]').waitFor({ timeout: 15000 });
  text = await bodyText(page);
  ok("UT-E2E-15", "概览无接入方空态文案", text.includes("还没有接入方"));
  state.latest.mode = "error";
  state.reset();
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-summary-error"]').waitFor({ timeout: 15000 });
  text = await bodyText(page);
  ok(
    "UT-E2E-15",
    "概览摘要读取失败只影响本面板",
    text.includes("上游余额摘要读取失败") && text.includes("快捷入口") && text.includes("最近变更"),
  );
  state.latest.mode = "fixture";

  // A1b. 打开页面自动刷新超过 5 分钟的过期快照
  state.latest.mode = "stale";
  state.reset();
  await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await waitUntil(() => state.batchCount === 1 && latestCount(state) >= 2, 10000);
  const autoBatch = batchRequests(state);
  const autoBody = autoBatch.length === 1 ? JSON.parse(autoBatch[0].postData || "{}") : {};
  const autoIds = Array.isArray(autoBody.provider_ids) ? autoBody.provider_ids : [];
  const expectedStaleIds = [
    "deepseek-main",
    "deepseek-zero",
    "deepseek-zero2",
    "minmax-never",
    "moonshot-fail",
    "moonshot-fail2",
    "zhipu-plan",
    "zhipu-plan2",
  ];
  ok(
    "UT-E2E-22",
    "打开概览自动刷新过期支持类接入方并跳不支持模板",
    autoBatch.length === 1 &&
      autoBody.refresh === false &&
      autoIds.length === expectedStaleIds.length &&
      expectedStaleIds.every((id) => autoIds.includes(id)) &&
      !autoIds.includes("openai-main") &&
      singleRequests(state).length === 0 &&
      latestCount(state) >= 2,
  );

  state.latest.mode = "stale";
  state.reset();
  await page.goto(BASE + "/providers/deepseek-main", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "DeepSeek 主号", exact: true }).waitFor({ timeout: 15000 });
  await page.waitForFunction(() => document.body.innerText.includes("¥88.88"), null, { timeout: 15000 });
  const detailAutoBatch = batchRequests(state);
  const detailAutoBody = detailAutoBatch.length === 1 ? JSON.parse(detailAutoBatch[0].postData || "{}") : {};
  ok(
    "UT-E2E-22",
    "打开详情自动刷新当前接入方并更新展示",
    detailAutoBatch.length === 1 &&
      JSON.stringify(detailAutoBody.provider_ids) === JSON.stringify(["deepseek-main"]) &&
      detailAutoBody.refresh === false &&
      singleRequests(state).length === 0 &&
      latestCount(state) >= 2 &&
      (await page.locator('[data-testid="provider-balance-panel"]').innerText()).includes("上游余额：¥88.88"),
  );
  state.latest.mode = "fixture";
  state.reset();

  // A2. 接入方列表卡片 + 批量查询
  state.reset();
  await page.goto(BASE + "/providers", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "接入方", exact: true }).waitFor({ timeout: 15000 });
  await page.waitForFunction(() => document.querySelectorAll('[data-testid="provider-balance-line"]').length === 9, null, {
    timeout: 15000,
  });
  ok("UT-E2E-11", "成本管理员可见批量入口", (await page.locator('[data-testid="provider-balance-batch"]').count()) === 1);
  const cards = await page.evaluate(() =>
    [...document.querySelectorAll("article")].map((article) => ({
      href: article.querySelector('a[href^="/providers/"]')?.getAttribute("href") ?? "",
      text: article.innerText,
    })),
  );
  const cardFor = (id) => cards.find((item) => item.href === "/providers/" + id)?.text ?? "";
  ok("UT-E2E-16", "列表卡片成功余额摘要", cardFor("deepseek-main").includes("上游余额：¥12.34"));
  ok(
    "UT-E2E-16",
    "列表卡片不支持原因",
    cardFor("openai-main").includes("不支持余额查询：需要管理员密钥才能查询"),
  );
  ok("UT-E2E-16", "列表卡片未查询", cardFor("minmax-never").includes("上游余额：未查询"));
  ok(
    "UT-E2E-16",
    "列表卡片查询失败与上次成功",
    cardFor("moonshot-fail").includes("最近查询失败：上游余额接口超时") &&
      cardFor("moonshot-fail").includes("上次成功"),
  );
  ok(
    "UT-E2E-16",
    "列表卡片套餐额度摘要",
    cardFor("zhipu-plan").includes("套餐额度：5h 已用 85% · 周 已用 60%"),
  );
  await waitUntil(() => onlyNeverAutoBatch(state), 10000);
  ok(
    "UT-E2E-22",
    "接入方列表只对缺失快照的支持类接入方自动刷新",
    onlyNeverAutoBatch(state),
  );
  await overflowCheck(page, "UT-E2E-14", "接入方列表");
  await leakCheck(page, "UT-E2E-14", "接入方列表");

  const dialog = page.locator('[data-testid="provider-balance-batch-dialog"]');
  await page.locator('[data-testid="provider-balance-batch"]').click();
  await dialog.waitFor({ timeout: 15000 });
  await dialog.locator('[data-testid="provider-balance-batch-results"]').waitFor({ timeout: 15000 });
  const batchSummary = (await dialog.locator('[data-testid="provider-balance-batch-summary"]').innerText()).replace(/\s+/g, " ");
  ok(
    "UT-E2E-09",
    "批量汇总计数正确",
    batchSummary.includes("总数 3") &&
      batchSummary.includes("成功 1") &&
      batchSummary.includes("不支持 1") &&
      batchSummary.includes("失败 1"),
  );
  const batchDialogText = await dialog.innerText();
  ok(
    "UT-E2E-10",
    "批量部分失败提示可见",
    batchDialogText.includes("部分接入方查询失败") &&
      batchDialogText.includes("失败 1 项") &&
      batchDialogText.includes("其余 2 项已返回结果"),
  );
  const batchRows = await dialog
    .locator('[data-testid="provider-balance-batch-row"]')
    .evaluateAll((els) =>
      els.map((el) => ({
        id: el.getAttribute("data-provider-id"),
        status: el.getAttribute("data-status"),
        text: el.innerText,
      })),
    );
  ok(
    "UT-E2E-10",
    "批量逐项状态与错误项可见",
    batchRows.length === 3 &&
      batchRows.some((row) => row.id === "deepseek-main" && row.status === "ok" && row.text.includes("¥12.34")) &&
      batchRows.some(
        (row) =>
          row.id === "openai-main" &&
          row.status === "unsupported" &&
          row.text.includes("需要管理员密钥才能查询"),
      ) &&
      batchRows.some(
        (row) =>
          row.id === "moonshot-fail" &&
          row.status === "error" &&
          row.text.includes("上游余额接口超时"),
      ),
  );
  const allIds = PROVIDER_META.map((item) => item.id);
  const initialBatchReqs = batchRequests(state).filter((item) => {
    const body = JSON.parse(item.postData || "{}");
    if (!("provider_ids" in body)) return true;
    return Array.isArray(body.provider_ids) && body.provider_ids.length === allIds.length;
  });
  ok(
    "UT-E2E-09",
    "批量请求默认查全部且 refresh=false",
    initialBatchReqs.length === 1 && JSON.parse(initialBatchReqs[0].postData || "{}").refresh === false,
  );
  const queriedStamp = localStamp(BATCH_PAYLOAD.queried_at);
  ok(
    "UT-E2E-09",
    "批量失败与不支持项展示本次 queried_at，不支持项注明没有调用上游",
    batchRows.some(
      (row) =>
        row.id === "openai-main" &&
        row.status === "unsupported" &&
        row.text.includes(queriedStamp) &&
        row.text.includes("没有调用上游"),
    ) &&
      batchRows.some(
        (row) => row.id === "moonshot-fail" && row.status === "error" && row.text.includes(queriedStamp),
      ),
  );

  // 子集多选：默认全选；取消部分后「查询所选」只查所选（refresh=false），空选禁用并提示；「刷新」对所选强制刷新
  const optionLocator = (id) =>
    dialog.locator('[data-testid="provider-balance-batch-option"][data-provider-id="' + id + '"]');
  await dialog.locator('[data-testid="provider-balance-batch-option"]').first().waitFor({ timeout: 10000 });
  const optionCount = await dialog.locator('[data-testid="provider-balance-batch-option"]').count();
  ok("UT-E2E-09", "批量对话框默认全选全部接入方", optionCount === PROVIDER_META.length);
  const keepIds = ["deepseek-main", "openai-main", "moonshot-fail"];
  for (const item of PROVIDER_META) {
    if (!keepIds.includes(item.id)) await optionLocator(item.id).uncheck();
  }
  const batchBeforeSubset = batchRequests(state).length;
  await dialog.locator('[data-testid="provider-balance-batch-query-selected"]').click();
  await waitUntil(() => batchRequests(state).length === batchBeforeSubset + 1, 10000);
  const subsetRequests = batchRequests(state).slice(batchBeforeSubset);
  const subsetBody = subsetRequests.length === 1 ? JSON.parse(subsetRequests[0].postData || "{}") : {};
  ok(
    "UT-E2E-09",
    "查询所选只查所选子集且 refresh=false",
    subsetRequests.length === 1 &&
      subsetBody.refresh === false &&
      Array.isArray(subsetBody.provider_ids) &&
      subsetBody.provider_ids.length === keepIds.length &&
      keepIds.every((id) => subsetBody.provider_ids.includes(id)),
  );
  await page.waitForFunction(
    (expected) => document.querySelectorAll('[data-testid="provider-balance-batch-row"]').length === expected,
    keepIds.length,
    { timeout: 10000 },
  );
  const subsetRows = await dialog
    .locator('[data-testid="provider-balance-batch-row"]')
    .evaluateAll((els) =>
      els.map((el) => ({ id: el.getAttribute("data-provider-id"), status: el.getAttribute("data-status"), text: el.innerText })),
    );
  ok(
    "UT-E2E-09",
    "子集逐项状态与汇总正确，失败/不支持项带 queried_at",
    subsetRows.length === 3 &&
      subsetRows.some((row) => row.id === "deepseek-main" && row.status === "ok") &&
      subsetRows.some(
        (row) =>
          row.id === "openai-main" &&
          row.status === "unsupported" &&
          row.text.includes(queriedStamp) &&
          row.text.includes("没有调用上游"),
      ) &&
      subsetRows.some(
        (row) => row.id === "moonshot-fail" && row.status === "error" && row.text.includes(queriedStamp),
      ),
  );

  const batchBeforeRefresh = batchRequests(state).length;
  await dialog.locator('[data-testid="provider-balance-batch-refresh"]').click();
  await waitUntil(() => batchRequests(state).length === batchBeforeRefresh + 1, 10000);
  const refreshRequests = batchRequests(state).slice(batchBeforeRefresh);
  const refreshBody = refreshRequests.length === 1 ? JSON.parse(refreshRequests[0].postData || "{}") : {};
  ok(
    "UT-E2E-09",
    "刷新按钮对当前所选强制刷新",
    refreshRequests.length === 1 &&
      refreshBody.refresh === true &&
      Array.isArray(refreshBody.provider_ids) &&
      refreshBody.provider_ids.length === keepIds.length &&
      keepIds.every((id) => refreshBody.provider_ids.includes(id)),
  );

  for (const id of keepIds) await optionLocator(id).uncheck();
  const emptyHintVisible = await dialog.locator('[data-testid="provider-balance-batch-empty-hint"]').isVisible();
  const emptyHintText = emptyHintVisible
    ? await dialog.locator('[data-testid="provider-balance-batch-empty-hint"]').innerText()
    : "";
  await page.waitForFunction(
    () =>
      document.querySelector('[data-testid="provider-balance-batch-query-selected"]')?.hasAttribute("disabled") &&
      document.querySelector('[data-testid="provider-balance-batch-refresh"]')?.hasAttribute("disabled"),
    null,
    { timeout: 10000 },
  ).catch(() => undefined);
  const queryDisabled = await dialog
    .locator('[data-testid="provider-balance-batch-query-selected"]')
    .isDisabled()
    .catch(() => false);
  const refreshDisabled = await dialog
    .locator('[data-testid="provider-balance-batch-refresh"]')
    .isDisabled()
    .catch(() => false);
  ok(
    "UT-E2E-09",
    "空选禁用执行并提示至少选择一个接入方",
    emptyHintVisible &&
      emptyHintText.includes("至少选择一个接入方") &&
      queryDisabled &&
      refreshDisabled,
  );
  await dialog.locator('[data-testid="provider-balance-batch-close"]').click();
  await dialog.waitFor({ state: "hidden", timeout: 10000 });

  // A3. 接入方详情：面板、历史切换、单查、刷新与缓存
  state.reset();
  await page.goto(BASE + "/providers/deepseek-main", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "DeepSeek 主号", exact: true }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-panel"]').waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-panel-summary"]').waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-history-content"]').waitFor({ timeout: 15000 });
  await page.waitForFunction(
    () => document.querySelectorAll('[data-testid="provider-balance-history-snapshot"]').length === 2,
    null,
    { timeout: 15000 },
  );
  ok(
    "UT-E2E-11",
    "成本管理员可见查询与历史入口",
    (await page.locator('[data-testid="provider-balance-query"]').count()) === 1 &&
      (await page.locator('[data-testid="provider-balance-history-range-7d"]').count()) === 1 &&
      (await page.locator('[data-testid="provider-balance-history-range-30d"]').count()) === 1 &&
      (await page.locator('[data-testid="provider-balance-history-range-90d"]').count()) === 1,
  );
  const panelText = await page.locator('[data-testid="provider-balance-panel"]').innerText();
  ok(
    "UT-E2E-17",
    "详情面板显示最新摘要与历史趋势",
    panelText.includes("上游余额：¥12.34") && panelText.includes("历史趋势"),
  );
  ok(
    "UT-E2E-21",
    "打开详情页快照未过期时不触发单查/批量/上游",
    upstreamTriggers(state).length === 0 &&
      state.requests.some(
        (item) => item.method === "GET" && item.path === "/api/providers/deepseek-main/balance/history" && item.search.includes("range=30d"),
      ),
  );

  const waitHistory = (range) =>
    page.waitForResponse(
      (res) => res.url().includes("/api/providers/deepseek-main/balance/history") && res.url().includes("range=" + range),
      { timeout: 15000 },
    );
  let waitRes = waitHistory("7d");
  await page.locator('[data-testid="provider-balance-history-range-7d"]').click();
  await waitRes;
  await page.waitForFunction(
    () => document.querySelectorAll('[data-testid="provider-balance-history-snapshot"]').length === 1,
    null,
    { timeout: 15000 },
  );
  waitRes = waitHistory("90d");
  await page.locator('[data-testid="provider-balance-history-range-90d"]').click();
  await waitRes;
  await page.waitForFunction(
    () => document.querySelectorAll('[data-testid="provider-balance-history-snapshot"]').length === 3,
    null,
    { timeout: 15000 },
  );
  ok(
    "UT-E2E-07",
    "历史 7 / 30 / 90 天切换请求参数与渲染正确",
    state.requests.some((item) => item.path.endsWith("/balance/history") && item.search.includes("range=7d")) &&
      state.requests.some((item) => item.path.endsWith("/balance/history") && item.search.includes("range=30d")) &&
      state.requests.some((item) => item.path.endsWith("/balance/history") && item.search.includes("range=90d")) &&
      (await page.locator('[data-testid="provider-balance-history"]').innerText()).includes("近 90 天"),
  );

  const waitSingle = (providerId, refresh) =>
    page.waitForRequest(
      (req) =>
        req.method() === "POST" &&
        new URL(req.url()).pathname === "/api/providers/" + providerId + "/balance" &&
        JSON.parse(req.postData() || "{}").refresh === refresh,
      { timeout: 15000 },
    );
  let waitReq = waitSingle("deepseek-main", false);
  await page.locator('[data-testid="provider-balance-query"]').click();
  await waitReq;
  const balanceDialog = page.locator('[data-testid="provider-balance-dialog"]');
  await balanceDialog.locator('[data-testid="provider-balance-result"]').waitFor({ timeout: 15000 });
  let dialogText = await balanceDialog.innerText();
  ok(
    "UT-E2E-01",
    "详情查询成功显示币种余额、抓取时间与缓存标记",
    dialogText.includes("CNY") &&
      dialogText.includes("¥12.34") &&
      dialogText.includes("抓取于") &&
      dialogText.includes("实时结果"),
  );
  await leakCheck(page, "UT-E2E-14", "详情查询对话框");

  waitReq = waitSingle("deepseek-main", true);
  await balanceDialog.locator('[data-testid="provider-balance-refresh"]').click();
  await waitReq;
  await page.waitForFunction(
    () => document.querySelector('[data-testid="provider-balance-cached"]')?.getAttribute("data-cached") === "true",
    null,
    { timeout: 15000 },
  );
  dialogText = await balanceDialog.innerText();
  ok("UT-E2E-06", "刷新发 refresh=true 且缓存标记更新", dialogText.includes("缓存结果"));
  const deepseekSingles = singleRequests(state).filter((item) => item.path === "/api/providers/deepseek-main/balance");
  ok(
    "UT-E2E-06",
    "单查请求 refresh 参数正确",
    deepseekSingles.some((item) => JSON.parse(item.postData || "{}").refresh === false) &&
      deepseekSingles.some((item) => JSON.parse(item.postData || "{}").refresh === true),
  );
  await balanceDialog.locator('[data-testid="provider-balance-close"]').click();
  await balanceDialog.waitFor({ state: "hidden", timeout: 10000 });
  await overflowCheck(page, "UT-E2E-14", "接入方详情");
  await leakCheck(page, "UT-E2E-14", "接入方详情");

  // A4. 套餐窗口与实验性提示
  state.reset();
  await page.goto(BASE + "/providers/zhipu-plan", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "智谱 Coding Plan", exact: true }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-panel-summary"]').waitFor({ timeout: 15000 });
  waitReq = waitSingle("zhipu-plan", false);
  await page.locator('[data-testid="provider-balance-query"]').click();
  await waitReq;
  const zhipuDialog = page.locator('[data-testid="provider-balance-dialog"]');
  await zhipuDialog.locator('[data-testid="provider-balance-result"]').waitFor({ timeout: 15000 });
  const zhipuText = await zhipuDialog.innerText();
  const zhipuPoolCount = await zhipuDialog.locator('[data-testid="provider-balance-pool"]').count();
  const zhipuBars = await zhipuDialog
    .locator('[data-testid="provider-balance-pool-bar"]')
    .evaluateAll((els) => els.map((el) => el.getAttribute("aria-valuenow")));
  ok(
    "UT-E2E-02",
    "套餐窗口显示 5h / 周进度与重置时间",
    zhipuPoolCount === 2 &&
      zhipuText.includes("5h") &&
      zhipuText.includes("周") &&
      zhipuText.includes("已用 30%") &&
      zhipuText.includes("剩余 70%") &&
      zhipuText.includes("已用 60%") &&
      zhipuText.includes("剩余 40%") &&
      zhipuText.includes("重置于") &&
      zhipuBars.includes("30") &&
      zhipuBars.includes("60"),
  );
  ok("UT-E2E-03", "实验性适配器显示提示", zhipuText.includes("实验性适配器"));
  await leakCheck(page, "UT-E2E-14", "套餐窗口对话框");
  await zhipuDialog.locator('[data-testid="provider-balance-close"]').click();
  await zhipuDialog.waitFor({ state: "hidden", timeout: 10000 });
  await overflowCheck(page, "UT-E2E-14", "套餐接入方详情");

  // A5. 不支持（非错误态）
  state.reset();
  await page.goto(BASE + "/providers/openai-main", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "OpenAI 主号", exact: true }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-panel-unsupported"]').waitFor({ timeout: 15000 });
  waitReq = waitSingle("openai-main", false);
  await page.locator('[data-testid="provider-balance-query"]').click();
  await waitReq;
  const openaiDialog = page.locator('[data-testid="provider-balance-dialog"]');
  await openaiDialog.locator('[data-testid="provider-balance-unsupported"]').waitFor({ timeout: 15000 });
  const openaiText = await openaiDialog.innerText();
  ok(
    "UT-E2E-04",
    "不支持显示原因文案且无错误态",
    openaiText.includes("这个接入方不支持余额查询") &&
      openaiText.includes("需要管理员密钥才能查询") &&
      (await openaiDialog.locator('[data-testid="provider-balance-error"]').count()) === 0,
  );
  await openaiDialog.locator('[data-testid="provider-balance-close"]').click();
  await openaiDialog.waitFor({ state: "hidden", timeout: 10000 });

  // A6. 查询失败与重试
  state.reset();
  await page.goto(BASE + "/providers/moonshot-fail", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "Moonshot 失败样本", exact: true }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-panel-error-state"]').waitFor({ timeout: 15000 });
  waitReq = waitSingle("moonshot-fail", false);
  await page.locator('[data-testid="provider-balance-query"]').click();
  await waitReq;
  const failDialog = page.locator('[data-testid="provider-balance-dialog"]');
  await failDialog.locator('[data-testid="provider-balance-error"]').waitFor({ timeout: 15000 });
  let failText = await failDialog.innerText();
  ok(
    "UT-E2E-05",
    "查询失败显示可读错误且不泄露原始内容",
    failText.includes("查询失败") && failText.includes("上游余额接口超时") && !failText.includes("RAW-UPSTREAM"),
  );
  waitReq = waitSingle("moonshot-fail", false);
  await failDialog.locator('[data-testid="provider-balance-retry"]').click();
  await waitReq;
  await failDialog.locator('[data-testid="provider-balance-result"]').waitFor({ timeout: 15000 });
  failText = await failDialog.innerText();
  const moonshotCalls = singleRequests(state).filter((item) => item.path === "/api/providers/moonshot-fail/balance");
  ok(
    "UT-E2E-05",
    "点击重试再次请求并显示成功结果",
    moonshotCalls.length === 2 && failText.includes("¥7.77") && failText.includes("实时结果"),
  );
  await failDialog.locator('[data-testid="provider-balance-close"]').click();
  await failDialog.waitFor({ state: "hidden", timeout: 10000 });

  // A7. 历史空态 + 详情面板读取失败隔离
  state.latest.mode = "error";
  state.reset();
  await page.goto(BASE + "/providers/minmax-never", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "MiniMax M Plan", exact: true }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-panel-error"]').waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-history-empty"]').waitFor({ timeout: 15000 });
  text = await bodyText(page);
  ok(
    "UT-E2E-17",
    "详情面板读取失败不影响页面其他区块",
    text.includes("MiniMax M Plan") && text.includes("线路") && text.includes("最新快照读取失败"),
  );
  ok(
    "UT-E2E-08",
    "历史空态文案正确",
    (await page.locator('[data-testid="provider-balance-history-empty"]').innerText()).includes("还没有历史快照"),
  );
  ok(
    "UT-E2E-21",
    "详情面板失败时仍不触发单查/批量/上游",
    upstreamTriggers(state).length === 0,
  );
  state.latest.mode = "fixture";

  // A8. 订阅管理「上游套餐额度」列
  state.reset();
  await page.goto(BASE + "/subscriptions", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "订阅管理", exact: true }).waitFor({ timeout: 15000 });
  await page.locator('[data-testid="subscription-quota-cell"]').first().waitFor({ timeout: 15000 });
  await page.waitForFunction(() => document.querySelectorAll('[data-testid="subscription-quota-cell"]').length === 6, null, {
    timeout: 15000,
  });
  const headers = await page.locator("table thead th").evaluateAll((els) => els.map((el) => el.innerText.trim()));
  ok("UT-E2E-18", "订阅表含「上游套餐额度」列", headers.includes("上游套餐额度"));
  const rowText = (id) => page.locator("table tbody tr").filter({ hasText: id }).innerText();
  const singleRow = await rowText("sub-single-zhipu");
  ok(
    "UT-E2E-18",
    "订阅单绑定显示窗口、已用 / 剩余百分比与重置时间",
    singleRow.includes("zhipu-plan") &&
      singleRow.includes("5h · 已用 85% · 剩余 15%") &&
      singleRow.includes("周 · 已用 60% · 剩余 40%") &&
      singleRow.includes("重置"),
  );
  const multiQuotaCell = page
    .locator("table tbody tr")
    .filter({ hasText: "sub-multi" })
    .locator('[data-testid="subscription-quota-cell"]');
  const multiRow = await multiQuotaCell.innerText();
  const multiItems = await multiQuotaCell.locator('[data-testid="subscription-quota-item"]').count();
  ok(
    "UT-E2E-18",
    "订阅多绑定去重、最多 3 个并折叠「另 N 个」",
    multiItems === 3 &&
      multiRow.includes("另 1 个") &&
      multiRow.includes("deepseek-main") &&
      multiRow.includes("无套餐额度") &&
      multiRow.includes("moonshot-fail") &&
      multiRow.includes("查询失败") &&
      !multiRow.includes("minmax-never"),
  );
  ok(
    "UT-E2E-18",
    "订阅未查询 / 不支持 / 无套餐额度 / 失败文案齐全",
    (await rowText("sub-unsupported")).includes("不支持：需要管理员密钥才能查询") &&
      (await rowText("sub-never")).includes("未查询") &&
      (await rowText("sub-no-quota")).includes("无套餐额度") &&
      (await rowText("sub-error")).includes("查询失败"),
  );
  const quotaLinks = await page
    .locator('[data-testid="subscription-quota-provider-link"]')
    .evaluateAll((els) => els.map((el) => el.getAttribute("href")));
  ok(
    "UT-E2E-18",
    "订阅额度列的接入方编号链接到详情页",
    quotaLinks.includes("/providers/zhipu-plan") &&
      quotaLinks.includes("/providers/deepseek-main") &&
      quotaLinks.includes("/providers/moonshot-fail"),
  );
  await waitUntil(() => onlyNeverAutoBatch(state), 10000);
  ok(
    "UT-E2E-22",
    "订阅页只对缺失快照的支持类接入方自动刷新",
    onlyNeverAutoBatch(state),
  );
  await overflowCheck(page, "UT-E2E-14", "订阅管理");
  await leakCheck(page, "UT-E2E-14", "订阅管理");

  // A9. 用量与花费口径 + 上游区块
  state.reset();
  await page.goto(BASE + "/usage-summary", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "用量汇总", exact: true }).waitFor({ timeout: 15000 });
  await page.getByText("org-a").first().waitFor({ timeout: 15000 });
  await page.locator('[data-testid="provider-balance-compact-list"]').waitFor({ timeout: 15000 });
  text = await bodyText(page);
  ok(
    "UT-E2E-19",
    "预算执行情况标注网关本地配额与估算花费口径",
    text.includes("网关本地配额与估算花费（不是上游账户余额）") &&
      text.includes("以上均为网关本地配额与估算花费，不是上游账户余额") &&
      text.includes("上游账户余额与套餐额度见下方或接入方详情"),
  );
  ok(
    "UT-E2E-19",
    "本地配额行字段与数据不变",
    text.includes("组织 · org-a") &&
      text.includes("已用 90%") &&
      text.includes("请求 40 / 100（余 60）") &&
      text.includes("项目 · proj-b"),
  );
  ok(
    "UT-E2E-19",
    "下方「上游余额与套餐额度」紧凑区块显示摘要与详情链接",
    text.includes("上游余额与套餐额度") &&
      (await page.locator('[data-testid="provider-balance-compact-row"]').count()) === 9 &&
      text.includes("上游余额：¥12.34") &&
      (await page.locator('[data-testid="provider-balance-provider-link"]').count()) === 9,
  );
  await waitUntil(() => onlyNeverAutoBatch(state), 10000);
  ok(
    "UT-E2E-22",
    "用量与花费页只对缺失快照的支持类接入方自动刷新",
    onlyNeverAutoBatch(state),
  );
  await overflowCheck(page, "UT-E2E-14", "用量汇总");
  await leakCheck(page, "UT-E2E-14", "用量汇总");

  // A10. 积分包口径与链接
  state.reset();
  await page.goto(BASE + "/credit-packs", { waitUntil: "domcontentloaded" });
  await page.getByText("平台积分余额快照").waitFor({ timeout: 15000 });
  text = await bodyText(page);
  ok(
    "UT-E2E-20",
    "积分包标题、口径说明与账本数据不变",
    text.includes("平台积分余额快照") &&
      text.includes("本地积分账本口径，不是上游账户余额") &&
      text.includes("39500"),
  );
  const creditLink = page.locator('[data-testid="credit-packs-upstream-balance-link"]');
  ok(
    "UT-E2E-20",
    "有权限时显示「查看上游余额 →」链接",
    (await creditLink.count()) === 1 &&
      (await creditLink.getAttribute("href")) === "/providers" &&
      (await creditLink.innerText()).includes("查看上游余额 →"),
  );
  ok("UT-E2E-21", "打开积分包不触发单查/批量/上游", upstreamTriggers(state).length === 0);
  await overflowCheck(page, "UT-E2E-14", "积分包");
  await leakCheck(page, "UT-E2E-14", "积分包");

  // A11. 模型治理说明与链接
  state.reset();
  await page.goto(BASE + "/governance", { waitUntil: "domcontentloaded" });
  await page.getByRole("heading", { name: "配额与模型治理", exact: true }).waitFor({ timeout: 15000 });
  await page.getByRole("tab", { name: "配额与限流", exact: true }).click();
  await page.getByText("这里配置的是网关本地配额与限流；上游账户余额与套餐额度见接入方详情").waitFor({
    timeout: 15000,
  });
  text = await bodyText(page);
  ok(
    "UT-E2E-20",
    "治理配额面板说明与数据不变",
    text.includes("这里配置的是网关本地配额与限流；上游账户余额与套餐额度见接入方详情") &&
      text.includes("配额说明样本") &&
      text.includes("org/org-a"),
  );
  const govLink = page.locator('[data-testid="governance-upstream-balance-link"]');
  ok(
    "UT-E2E-20",
    "有权限时显示「接入方余额 →」链接",
    (await govLink.count()) === 1 &&
      (await govLink.getAttribute("href")) === "/providers" &&
      (await govLink.innerText()).includes("接入方余额 →"),
  );
  ok("UT-E2E-21", "打开模型治理不触发单查/批量/上游", upstreamTriggers(state).length === 0);
  await overflowCheck(page, "UT-E2E-14", "模型治理");
  await leakCheck(page, "UT-E2E-14", "模型治理");

  await costUI.ctx.close();

  // ── B. 内部只读：可见查询 / 历史 / 批量入口 ─────────────────────
  const viewerUI = await loginUI(browser, "pb-viewer", P_VIEWER);
  await viewerUI.page.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await viewerUI.page.locator('[data-testid="provider-balance-overview-counts"]').waitFor({ timeout: 15000 });
  text = await bodyText(viewerUI.page);
  ok("UT-E2E-12", "内部只读概览可见上游余额摘要", text.includes("已查询 7 · 余额不足 2"));
  await viewerUI.page.goto(BASE + "/providers", { waitUntil: "domcontentloaded" });
  await viewerUI.page.getByRole("heading", { name: "接入方", exact: true }).waitFor({ timeout: 15000 });
  await viewerUI.page.locator('[data-testid="provider-balance-batch"]').waitFor({ timeout: 15000 });
  await viewerUI.page.locator('[data-testid="provider-balance-line"]').first().waitFor({ timeout: 15000 });
  ok("UT-E2E-12", "内部只读列表可见批量入口与卡片摘要", true);
  await viewerUI.page.goto(BASE + "/providers/deepseek-main", { waitUntil: "domcontentloaded" });
  await viewerUI.page.getByRole("heading", { name: "DeepSeek 主号", exact: true }).waitFor({ timeout: 15000 });
  await viewerUI.page.locator('[data-testid="provider-balance-query"]').waitFor({ timeout: 15000 });
  await viewerUI.page.locator('[data-testid="provider-balance-history-range-7d"]').waitFor({ timeout: 15000 });
  ok(
    "UT-E2E-12",
    "内部只读详情可见查询与历史入口",
    (await viewerUI.page.locator('[data-testid="provider-balance-query"]').count()) === 1 &&
      (await viewerUI.page.locator('[data-testid="provider-balance-panel"]').count()) === 1,
  );
  await viewerUI.ctx.close();

  // ── C. 外部账号：入口不可见、直接访问受限 ───────────────────────
  const extUI = await loginUI(browser, "pb-ext", P_EXT);
  await extUI.page.waitForURL(/\/security$/, { timeout: 15000 });
  const sideText = await extUI.page.evaluate(
    () => document.querySelector('[data-slot="sidebar"]')?.innerText ?? "",
  );
  ok(
    "UT-E2E-13",
    "外部账号侧栏不显示概览与接入方入口",
    !sideText.includes("概览") && !sideText.includes("接入方"),
  );
  await extUI.page.goto(BASE + "/providers", { waitUntil: "domcontentloaded" });
  await extUI.page.waitForTimeout(600);
  ok("UT-E2E-13", "外部账号直接访问接入方页转安全页", extUI.page.url().endsWith("/security"));
  ok(
    "UT-E2E-13",
    "外部账号打开页面不请求 latest 摘要与自动刷新",
    latestCount(extUI.state) === 0 && batchRequests(extUI.state).length === 0,
  );
  await extUI.ctx.close();

  // ── D. 无 provider_balance.read 权限：不渲染摘要、不请求 latest ──
  const noPerm = await loginUI(browser, "pb-cost", P_COST, { stripProviderBalance: true });
  const np = noPerm.page;
  const ns = noPerm.state;
  await np.getByRole("heading", { name: "概览" }).waitFor({ timeout: 15000 });
  await np.waitForTimeout(500);
  text = await bodyText(np);
  ok(
    "UT-E2E-15",
    "无权限概览不渲染摘要且 latest 零请求",
    (await np.locator('[data-testid="provider-balance-summary-panel"]').count()) === 0 &&
      latestCount(ns) === 0 &&
      batchRequests(ns).length === 0 &&
      text.includes("快捷入口"),
  );

  ns.reset();
  await np.goto(BASE + "/providers", { waitUntil: "domcontentloaded" });
  await np.getByRole("heading", { name: "接入方", exact: true }).waitFor({ timeout: 15000 });
  await np.waitForFunction(() => document.querySelectorAll("article").length === 9, null, { timeout: 15000 });
  ok(
    "UT-E2E-16",
    "无权限接入方列表不渲染摘要行 / 批量按钮且 latest 零请求",
    (await np.locator('[data-testid="provider-balance-line"]').count()) === 0 &&
      (await np.locator('[data-testid="provider-balance-batch"]').count()) === 0 &&
      latestCount(ns) === 0,
  );

  ns.reset();
  await np.goto(BASE + "/providers/deepseek-main", { waitUntil: "domcontentloaded" });
  await np.getByRole("heading", { name: "DeepSeek 主号", exact: true }).waitFor({ timeout: 15000 });
  await np.waitForTimeout(400);
  ok(
    "UT-E2E-17",
    "无权限详情不渲染查询按钮 / 余额面板且 latest 零请求",
    (await np.locator('[data-testid="provider-balance-query"]').count()) === 0 &&
      (await np.locator('[data-testid="provider-balance-panel"]').count()) === 0 &&
      latestCount(ns) === 0 &&
      batchRequests(ns).length === 0 &&
      upstreamTriggers(ns).length === 0,
  );

  ns.reset();
  await np.goto(BASE + "/usage-summary", { waitUntil: "domcontentloaded" });
  await np.getByRole("heading", { name: "用量汇总", exact: true }).waitFor({ timeout: 15000 });
  await np.getByText("org-a").first().waitFor({ timeout: 15000 });
  await np.waitForTimeout(400);
  text = await bodyText(np);
  ok(
    "UT-E2E-19",
    "无权限用量汇总保留口径说明、不渲染上游区块且 latest 零请求",
    text.includes("网关本地配额与估算花费（不是上游账户余额）") &&
      text.includes("以上均为网关本地配额与估算花费，不是上游账户余额") &&
      (await np.locator('[data-testid="provider-balance-summary-panel"]').count()) === 0 &&
      latestCount(ns) === 0,
  );

  ns.reset();
  await np.goto(BASE + "/subscriptions", { waitUntil: "domcontentloaded" });
  await np.getByRole("heading", { name: "订阅管理", exact: true }).waitFor({ timeout: 15000 });
  await np.locator("table").waitFor({ timeout: 15000 });
  const noPermHeaders = await np.locator("table thead th").evaluateAll((els) => els.map((el) => el.innerText.trim()));
  ok(
    "UT-E2E-18",
    "无权限订阅表整列隐藏且 latest 零请求",
    !noPermHeaders.includes("上游套餐额度") &&
      (await np.locator('[data-testid="subscription-quota-cell"]').count()) === 0 &&
      latestCount(ns) === 0,
  );

  ns.reset();
  await np.goto(BASE + "/credit-packs", { waitUntil: "domcontentloaded" });
  await np.getByText("平台积分余额快照").waitFor({ timeout: 15000 });
  text = await bodyText(np);
  ok(
    "UT-E2E-20",
    "无权限积分包保留口径说明但不显示上游余额链接",
    text.includes("本地积分账本口径，不是上游账户余额") &&
      (await np.locator('[data-testid="credit-packs-upstream-balance-link"]').count()) === 0,
  );

  ns.reset();
  await np.goto(BASE + "/governance", { waitUntil: "domcontentloaded" });
  await np.getByRole("heading", { name: "配额与模型治理", exact: true }).waitFor({ timeout: 15000 });
  await np.getByRole("tab", { name: "配额与限流", exact: true }).click();
  await np.getByText("这里配置的是网关本地配额与限流；上游账户余额与套餐额度见接入方详情").waitFor({
    timeout: 15000,
  });
  ok(
    "UT-E2E-20",
    "无权限治理面板保留口径说明但不显示接入方余额链接",
    (await np.locator('[data-testid="governance-upstream-balance-link"]').count()) === 0 &&
      latestCount(ns) === 0,
  );
  await noPerm.ctx.close();

  // ── E. 服务日志零明文 ───────────────────────────────────────────
  await sleep(300);
  const logText = fs.readFileSync(LOG_FILE, "utf8");
  for (const secret of secrets) ok("UT-E2E-14", "服务日志不含明文口令", !logText.includes(secret));
  for (const secret of sessionSecrets) ok("UT-E2E-14", "服务日志不含会话凭据", !logText.includes(secret));

  const cases = [...new Set(passed.map((entry) => entry.split(" ")[0]))].sort();
  console.log(
    JSON.stringify(
      {
        ok: true,
        port: PORT,
        checks: passed.length,
        cases,
      },
      null,
      2,
    ),
  );
} catch (err) {
  failure = err;
  console.error(String(err?.stack ?? err));
} finally {
  if (browser) {
    try {
      await browser.close();
    } catch {}
  }
  for (const child of children) {
    try {
      child.kill("SIGTERM");
    } catch {}
  }
  try {
    fs.closeSync(logFd);
  } catch {}
  await sleep(300);
  fs.rmSync(TMP, { recursive: true, force: true });
}
if (failure) process.exit(1);
