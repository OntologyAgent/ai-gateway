import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  PROVIDER_BALANCE_ACTION,
  ERROR_TEXT,
  UNSUPPORTED_REASON_TEXT,
  POOL_STATE_TEXT,
  HISTORY_RANGE_OPTIONS,
  HISTORY_RANGES,
  errorText,
  balanceErrorText,
  unsupportedReasonText,
  supportLabel,
  currencyPrefix,
  formatAmount,
  clampPercent,
  formatPercent,
  formatTimestamp,
  formatRelativeTime,
  formatFetchedAt,
  cacheLabel,
  experimentalLabel,
  balanceTypeLabel,
  poolWindowLabel,
  poolUsedPercent,
  poolRemainingPercent,
  poolState,
  poolUsageText,
  quotaPoolSummaryText,
  highestUsedPool,
  sortBalanceItems,
  sortQuotaPools,
  balanceItemsOf,
  quotaPoolsOf,
  balanceEmptyState,
  presetBalanceSupport,
  providerBalanceSummary,
  providerBalanceAttentions,
  collectAttention,
  overviewBalanceSummary,
  overviewCountsText,
  subscriptionQuotaSummary,
  batchItemToLatestEntry,
  batchItemSummary,
  computeBatchSummary,
  batchSummaryOf,
  batchSummaryText,
  normalizeBalanceSeries,
  normalizeQuotaSeries,
  historySnapshots,
  historyEmptyState,
  balanceSeriesLabel,
  quotaSeriesLabel,
  historySnapshotBalanceText,
  historySnapshotQuotaText,
  historyRangeLabel,
  normalizeHistoryRange,
  historyRangeParams,
  canReadProviderBalance,
  summaryPanelShouldRender,
  AUTO_REFRESH_STALE_MS,
  AUTO_REFRESH_CHUNK_SIZE,
  isBalanceEntryStale,
  staleBalanceProviderIds,
  chunkProviderIds,
  fetchProviderBalances,
  fetchProviderBalanceLatestWithAutoRefresh,
} from "../../src/lib/providerBalance.ts";

function localStamp(iso) {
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
}

function entry(overrides = {}) {
  return {
    provider_id: "deepseek-main",
    provider_name: "DeepSeek 主号",
    preset_id: "deepseek",
    enabled: true,
    support: "supported",
    unsupported_reason: null,
    latest: null,
    last_success_at: null,
    ...overrides,
  };
}

function okLatest(overrides = {}) {
  return {
    status: "ok",
    fetched_at: "2026-12-23T02:00:00Z",
    error_code: null,
    balance: { items: [] },
    quota: { pools: [] },
    ...overrides,
  };
}

function cnyItem(overrides = {}) {
  return {
    type: "wallet",
    currency: "CNY",
    remaining: "12.34",
    total: "20.00",
    unlimited: false,
    available: true,
    components: [],
    ...overrides,
  };
}

function percentPool(overrides = {}) {
  return {
    id: "tokens_5h",
    window: "5h",
    unit: "%",
    limit: 100,
    used: 30,
    remaining: 70,
    reset_at: "2026-12-23T07:00:00Z",
    unlimited: false,
    state: "ok",
    ...overrides,
  };
}

test("UT-FE-01 错误码都有中文文案，未知码与空值有兜底", () => {
  const required = [
    "invalid_provider_id",
    "invalid_provider_ids",
    "invalid_history_query",
    "invalid_request",
    "registry_not_configured",
    "registry_unreadable",
    "provider_not_found",
    "admin_token_not_configured",
    "gateway_auth_failed",
    "gateway_unreachable",
    "gateway_invalid_json",
    "gateway_http_error",
    "balance_history_not_ready",
    "credential_unavailable",
    "balance_unreachable",
    "balance_timeout",
    "balance_http_error",
    "balance_response_too_large",
    "balance_invalid_json",
    "balance_parse_failed",
    "balance_config_invalid",
    "balance_error",
    "gateway_endpoint_missing",
    "presets_unavailable",
    "no_adapter",
    "unknown_preset",
    "no_active_plan",
    "requires_admin_key",
    "requires_cloud_credentials",
    "no_public_api",
    "inference_key_not_accepted",
    "custom_required",
    "unsupported",
    "forbidden",
  ];
  for (const code of required) {
    assert.ok(ERROR_TEXT[code], "缺少错误码文案：" + code);
    assert.match(ERROR_TEXT[code], /[\u4e00-\u9fa5]/, code + " 应该是中文");
  }
  assert.equal(errorText("balance_timeout"), ERROR_TEXT.balance_timeout);
  assert.equal(errorText("balance_http_error", 401), "上游余额接口返回错误（HTTP 401）");
  assert.equal(errorText("brand_new_code"), "余额查询失败（brand_new_code）");
  assert.ok(!errorText("brand_new_code").includes("undefined"));
  assert.equal(errorText(null, 502), "余额查询失败（HTTP 502）");
  assert.equal(errorText(undefined), "余额查询失败");
});

test("UT-FE-02 不支持原因与运行时原因都有中文文案", () => {
  const reasons = [
    "unknown_preset",
    "no_adapter",
    "no_public_api",
    "requires_admin_key",
    "requires_cloud_credentials",
    "inference_key_not_accepted",
    "custom_required",
    "no_active_plan",
    "gateway_endpoint_missing",
    "presets_unavailable",
    "unsupported",
  ];
  for (const reason of reasons) {
    assert.ok(UNSUPPORTED_REASON_TEXT[reason], "缺少不支持原因文案：" + reason);
    assert.match(UNSUPPORTED_REASON_TEXT[reason], /[\u4e00-\u9fa5]/);
    assert.equal(unsupportedReasonText(reason), UNSUPPORTED_REASON_TEXT[reason]);
  }
  assert.ok(unsupportedReasonText("some_new_reason").includes("some_new_reason"));
  assert.ok(unsupportedReasonText("some_new_reason").includes("不支持"));
  assert.equal(unsupportedReasonText(null), "不支持查询上游余额");
  assert.equal(supportLabel("supported"), "支持");
  assert.equal(supportLabel("experimental"), "实验性支持");
  assert.equal(supportLabel("unsupported"), "不支持");
  assert.equal(supportLabel("unknown"), "能力未知");
  assert.equal(supportLabel("other"), "other");
});

test("UT-FE-03 金额格式化：空、0、小数、大数、负数与币种符号", () => {
  assert.equal(formatAmount(null, "CNY"), "—");
  assert.equal(formatAmount(undefined, "CNY"), "—");
  assert.equal(formatAmount("", "CNY"), "—");
  assert.equal(formatAmount("abc", "CNY"), "—");
  assert.equal(formatAmount(NaN, "CNY"), "—");
  assert.equal(formatAmount(Infinity, "CNY"), "—");

  assert.equal(formatAmount("0", "CNY"), "¥0.00");
  assert.equal(formatAmount(0, "USD"), "$0.00");
  assert.equal(formatAmount("12.3", "CNY"), "¥12.30");
  assert.equal(formatAmount("12.3456", "CNY"), "¥12.3456");
  assert.equal(formatAmount("9.9999999", "USD"), "$10.00");
  assert.equal(formatAmount("-5.5", "CNY"), "-¥5.50");
  assert.equal(formatAmount("1234567.891", "USD"), "$1,234,567.891");
  assert.equal(formatAmount("999999999999999999999999.99", "CNY"), "¥999,999,999,999,999,999,999,999.99");
  assert.equal(formatAmount("7.25", "EUR"), "EUR 7.25");
  assert.equal(formatAmount("7.25", null), "7.25");
  assert.equal(currencyPrefix("CNY"), "¥");
  assert.equal(currencyPrefix("usd"), "$");
  assert.equal(currencyPrefix(""), "");
});

test("UT-FE-04 百分比 clamp、一位小数、额度池使用率与 exhausted 状态", () => {
  assert.equal(clampPercent(-10), 0);
  assert.equal(clampPercent(120), 100);
  assert.equal(clampPercent("82.46"), 82.5);
  assert.equal(clampPercent(null), null);
  assert.equal(clampPercent("abc"), null);
  assert.equal(formatPercent(-1), "0%");
  assert.equal(formatPercent(120), "100%");
  assert.equal(formatPercent(82), "82%");
  assert.equal(formatPercent(82.46), "82.5%");
  assert.equal(formatPercent(null), "—");

  assert.equal(poolUsedPercent(percentPool({ used: 30, remaining: 70 })), 30);
  assert.equal(poolUsedPercent(percentPool({ used: 150, remaining: -50 })), 100);
  assert.equal(poolUsedPercent(percentPool({ used: null, remaining: 20 })), 80);
  assert.equal(poolUsedPercent({ unit: "tokens", used: 40, remaining: 60, limit: 100 }), 40);
  assert.equal(poolUsedPercent({ unit: "tokens", used: 2, remaining: 8 }), 20);
  assert.equal(poolRemainingPercent(percentPool({ used: 30, remaining: 70 })), 70);
  assert.equal(poolRemainingPercent({ unit: "tokens", remaining: 25, limit: 100 }), 25);
  assert.equal(poolRemainingPercent(percentPool({ used: 30, remaining: null })), 70);

  assert.equal(poolState(percentPool({ used: 10 })), "ok");
  assert.equal(poolState(percentPool({ used: 79.9 })), "ok");
  assert.equal(poolState(percentPool({ used: 80 })), "high");
  assert.equal(poolState(percentPool({ used: 99.9 })), "high");
  assert.equal(poolState(percentPool({ used: 100, remaining: 0 })), "exhausted");
  assert.equal(poolState(percentPool({ used: 0, remaining: 0 })), "exhausted");
  assert.equal(poolState({ window: "5h", unit: "%", unlimited: true }), "unlimited");
  assert.equal(poolState({ window: "5h", unit: "%" }), "unknown");
  assert.equal(POOL_STATE_TEXT.exhausted, "已用尽");
});

test("UT-FE-05 多币种排序稳定：CNY 在前，其余按字母序，原顺序兜底", () => {
  const items = [
    cnyItem({ type: "credits", currency: "USD", remaining: "3.00" }),
    cnyItem({ type: "wallet", currency: "USD", remaining: "4.00" }),
    cnyItem({ type: "wallet", currency: "CNY", remaining: "5.00" }),
    cnyItem({ type: "wallet", currency: "EUR", remaining: "6.00" }),
    cnyItem({ type: "wallet", currency: "CNY", remaining: "7.00" }),
  ];
  const snapshot = JSON.stringify(items);
  const sorted = sortBalanceItems(items);
  assert.deepEqual(
    sorted.map((item) => item.currency + ":" + item.remaining),
    ["CNY:5.00", "CNY:7.00", "EUR:6.00", "USD:3.00", "USD:4.00"],
  );
  assert.equal(JSON.stringify(items), snapshot, "不应修改入参");
  assert.deepEqual(sortBalanceItems(null), []);
  assert.deepEqual(sortBalanceItems([null, undefined, cnyItem()]).length, 1);

  const pools = [
    percentPool({ id: "weekly", window: "weekly", used: 10 }),
    percentPool({ id: "daily", window: "daily", used: 10 }),
    percentPool({ id: "tokens_5h_b", window: "5h", used: 10 }),
    percentPool({ id: "tokens_5h_a", window: "5h", used: 10 }),
  ];
  assert.deepEqual(
    sortQuotaPools(pools).map((pool) => pool.id),
    ["tokens_5h_a", "tokens_5h_b", "daily", "weekly"],
  );
  const kimiPools = [
    percentPool({ id: "tokens_month_code", window: "month_code", used: 10 }),
    percentPool({ id: "tokens_month_total", window: "month_total", used: 20 }),
    percentPool({ id: "tokens_week", window: "week", used: 30 }),
    percentPool({ id: "tokens_5h", window: "5h", used: 40 }),
  ];
  assert.deepEqual(
    sortQuotaPools(kimiPools).map((pool) => pool.id),
    ["tokens_5h", "tokens_week", "tokens_month_total", "tokens_month_code"],
  );
  assert.deepEqual(sortQuotaPools(undefined), []);
});

test("UT-FE-06 趋势整理：余额按币种、额度按池，时间升序", () => {
  const history = {
    trend: {
      balance_series: [
        {
          currency: "USD",
          type: "credits",
          points: [
            { fetched_at: "2026-12-23T03:00:00Z", remaining: "8", total: "10" },
            { fetched_at: "2026-12-23T01:00:00Z", remaining: "9", total: "10" },
          ],
        },
        {
          currency: "CNY",
          type: "wallet",
          points: [
            { fetched_at: "2026-12-23T02:00:00Z", remaining: "12", total: "20" },
            { fetched_at: "2026-12-23T00:00:00Z", remaining: "13", total: "20" },
          ],
        },
      ],
      quota_series: [
        {
          pool_id: "weekly",
          window: "weekly",
          unit: "%",
          points: [
            { fetched_at: "2026-12-23T03:00:00Z", used: 60, remaining: 40, limit: 100 },
            { fetched_at: "2026-12-23T01:00:00Z", used: 50, remaining: 50, limit: 100 },
          ],
        },
        {
          pool_id: "tokens_5h",
          window: "5h",
          unit: "%",
          points: [
            { fetched_at: "2026-12-23T02:00:00Z", used: 30, remaining: 70, limit: 100 },
            { fetched_at: "2026-12-23T00:00:00Z", used: 20, remaining: 80, limit: 100 },
          ],
        },
      ],
    },
  };
  const balance = normalizeBalanceSeries(history);
  assert.deepEqual(
    balance.map((series) => series.currency + ":" + series.type),
    ["CNY:wallet", "USD:credits"],
  );
  assert.deepEqual(
    balance[0].points.map((point) => point.remaining),
    ["13", "12"],
  );
  assert.equal(balanceSeriesLabel(balance[0]), "CNY · 钱包余额");

  const quota = normalizeQuotaSeries(history);
  assert.deepEqual(
    quota.map((series) => series.pool_id),
    ["tokens_5h", "weekly"],
  );
  assert.deepEqual(
    quota[0].points.map((point) => point.used),
    [20, 30],
  );
  assert.ok(quotaSeriesLabel(quota[0]).includes("5h"));

  assert.deepEqual(normalizeBalanceSeries(null), []);
  assert.deepEqual(normalizeQuotaSeries({ trend: { quota_series: null } }), []);
});

test("UT-FE-07 缓存与实验性文案", () => {
  assert.equal(cacheLabel(true), "缓存结果");
  assert.equal(cacheLabel(false), "实时结果");
  assert.equal(cacheLabel(undefined), "实时结果");
  assert.match(experimentalLabel(true), /实验性/);
  assert.equal(experimentalLabel(false), "");
  assert.equal(experimentalLabel(undefined), "");
});

test("UT-FE-08 时间格式：本地展示、null 占位、相对时间", () => {
  const iso = "2026-12-23T02:00:00Z";
  assert.equal(formatTimestamp(iso), localStamp(iso));
  assert.equal(formatTimestamp(null), "—");
  assert.equal(formatTimestamp(undefined), "—");
  assert.equal(formatTimestamp(""), "—");
  assert.equal(formatTimestamp("not-a-time"), "not-a-time");

  const base = Date.parse(iso);
  assert.equal(formatRelativeTime(iso, base + 30 * 1000), "刚刚");
  assert.equal(formatRelativeTime(iso, base + 5 * 60 * 1000), "5 分钟前");
  assert.equal(formatRelativeTime(iso, base + 2 * 3600 * 1000), "2 小时前");
  assert.equal(formatRelativeTime(iso, base + 3 * 86400 * 1000), "3 天前");
  assert.equal(formatRelativeTime(null, base), "—");

  const fetched = formatFetchedAt(iso, base + 2 * 3600 * 1000);
  assert.ok(fetched.startsWith("抓取于 "));
  assert.ok(fetched.includes(localStamp(iso)));
  assert.ok(fetched.includes("2 小时前"));
  assert.equal(formatFetchedAt(null), "—");
});

test("UT-FE-09 批量汇总与逐项状态一致", () => {
  const results = [
    { provider_id: "a", provider_name: "A", status: "ok", fetched_at: "2026-12-23T02:00:00Z", balance: { items: [cnyItem()] }, quota: { pools: [] } },
    { provider_id: "b", provider_name: "B", status: "unsupported", reason: "requires_admin_key" },
    { provider_id: "c", provider_name: "C", status: "error", error: "balance_timeout" },
    { provider_id: "d", provider_name: "D", status: "ok", fetched_at: "2026-12-23T02:00:00Z", balance: { items: [] }, quota: { pools: [percentPool({ used: 90 })] } },
  ];
  const counts = computeBatchSummary(results);
  assert.deepEqual(counts, { total: 4, ok: 2, unsupported: 1, error: 1 });
  assert.deepEqual(batchSummaryOf({ summary: { total: 99, ok: 0, unsupported: 0, error: 0 }, results }), counts);
  assert.deepEqual(batchSummaryOf(null), { total: 0, ok: 0, unsupported: 0, error: 0 });
  assert.equal(batchSummaryText(counts), "共 4 项 · 成功 2 · 不支持 1 · 失败 1");

  const okSummary = batchItemSummary(results[0]);
  assert.equal(okSummary.kind, "ok");
  assert.ok(okSummary.text.includes("¥12.34"));
  const unsupportedSummary = batchItemSummary(results[1]);
  assert.equal(unsupportedSummary.kind, "unsupported");
  assert.ok(unsupportedSummary.text.includes("管理员密钥"));
  const errorSummary = batchItemSummary(results[2]);
  assert.equal(errorSummary.kind, "error");
  assert.ok(errorSummary.text.includes("超时"));
  const poolSummary = batchItemSummary(results[3]);
  assert.equal(poolSummary.kind, "ok");
  assert.ok(poolSummary.text.includes("5h"));
  assert.ok(poolSummary.text.includes("90%"));

  const converted = batchItemToLatestEntry(results[2]);
  assert.equal(converted.latest.status, "error");
  assert.equal(converted.latest.error_code, "balance_timeout");
});

test("UT-FE-10 历史范围标签与请求参数映射", () => {
  assert.deepEqual([...HISTORY_RANGES], ["7d", "30d", "90d"]);
  assert.deepEqual(
    HISTORY_RANGE_OPTIONS.map((item) => [item.value, item.label]),
    [
      ["7d", "7 天"],
      ["30d", "30 天"],
      ["90d", "90 天"],
    ],
  );
  assert.equal(historyRangeLabel("7d"), "近 7 天");
  assert.equal(historyRangeLabel("30d"), "近 30 天");
  assert.equal(historyRangeLabel("90d"), "近 90 天");
  assert.equal(historyRangeLabel("bogus"), "近 30 天");
  assert.equal(normalizeHistoryRange("7d"), "7d");
  assert.equal(normalizeHistoryRange(null), "30d");
  assert.equal(normalizeHistoryRange("12m"), "30d");
  assert.deepEqual(historyRangeParams("7d"), { range: "7d", limit: 200 });
  assert.deepEqual(historyRangeParams("90d", 50), { range: "90d", limit: 50 });
  assert.deepEqual(historyRangeParams("bad", 9999), { range: "30d", limit: 500 });
});

test("UT-FE-11 空态标记：无余额、无窗口、无历史", () => {
  assert.equal(balanceEmptyState({ balance: { items: [] }, quota: { pools: [] } }), "all");
  assert.equal(balanceEmptyState(null), "all");
  assert.equal(balanceEmptyState({ balance: { items: [] }, quota: { pools: [percentPool()] } }), "balance");
  assert.equal(balanceEmptyState({ balance: { items: [cnyItem()] }, quota: { pools: [] } }), "quota");
  assert.equal(balanceEmptyState({ balance: { items: [cnyItem()] }, quota: { pools: [percentPool()] } }), null);
  assert.deepEqual(balanceItemsOf(null), []);
  assert.deepEqual(quotaPoolsOf({ quota: { pools: [percentPool(), null] } }).length, 1);

  const empty = historyEmptyState({ snapshots: [], trend: { balance_series: [], quota_series: [] } });
  assert.equal(empty.empty, true);
  assert.equal(empty.hasSnapshots, false);
  assert.equal(historyEmptyState(null).empty, true);

  const snapsOnly = historyEmptyState({ snapshots: [{ status: "error", fetched_at: "2026-12-23T02:00:00Z" }], trend: { balance_series: [], quota_series: [] } });
  assert.equal(snapsOnly.empty, false);
  assert.equal(snapsOnly.hasSnapshots, true);
  assert.equal(snapsOnly.hasBalanceSeries, false);
  const seriesOnly = historyEmptyState({ snapshots: [], trend: { balance_series: [{ currency: "CNY", type: "wallet", points: [] }], quota_series: [] } });
  assert.equal(seriesOnly.empty, false);
  assert.equal(seriesOnly.hasBalanceSeries, true);
  assert.equal(historySnapshots({ snapshots: null }).length, 0);
});

test("UT-FE-12 模板能力判定：缺 balance 字段按不支持处理", () => {
  assert.deepEqual(presetBalanceSupport({ balance: { status: "supported", adapter: "deepseek_balance", experimental: false } }), {
    support: "supported",
    reason: null,
  });
  assert.deepEqual(presetBalanceSupport({ balance: { status: "supported", experimental: true } }), {
    support: "experimental",
    reason: null,
  });
  assert.deepEqual(presetBalanceSupport({ balance: { status: "unsupported", reason: "requires_admin_key" } }), {
    support: "unsupported",
    reason: "requires_admin_key",
  });
  assert.deepEqual(presetBalanceSupport({ balance: { status: "unsupported" } }), {
    support: "unsupported",
    reason: "no_adapter",
  });
  assert.deepEqual(presetBalanceSupport({}), { support: "unsupported", reason: "no_adapter" });
  assert.deepEqual(presetBalanceSupport({ balance: null }), { support: "unsupported", reason: "no_adapter" });
  assert.deepEqual(presetBalanceSupport(null), { support: "unsupported", reason: "no_adapter" });
});

test("UT-PANEL-01 最新摘要格式化：单币种、多币种、无限、不可用、最高额度池", () => {
  const never = providerBalanceSummary(entry());
  assert.equal(never.kind, "never");
  assert.equal(never.text, "上游余额：未查询");
  assert.equal(never.valueText, "未查询");

  const single = providerBalanceSummary(entry({ latest: okLatest({ balance: { items: [cnyItem()] } }) }));
  assert.equal(single.kind, "ok");
  assert.equal(single.text, "上游余额：¥12.34");
  assert.equal(single.valueText, "¥12.34");

  const multi = providerBalanceSummary(
    entry({
      latest: okLatest({
        balance: {
          items: [
            cnyItem({ currency: "USD", remaining: "3.50" }),
            cnyItem({ currency: "CNY", remaining: "12.34" }),
          ],
        },
      }),
    }),
  );
  assert.equal(multi.text, "上游余额：¥12.34 等 2 种");
  assert.deepEqual(
    multi.balanceItems.map((item) => item.currency),
    ["CNY", "USD"],
  );

  const unlimited = providerBalanceSummary(
    entry({ latest: okLatest({ balance: { items: [cnyItem({ remaining: null, total: null, unlimited: true })] } }) }),
  );
  assert.equal(unlimited.text, "上游余额：无限");

  const unavailable = providerBalanceSummary(
    entry({ latest: okLatest({ balance: { items: [cnyItem({ available: false })] } }) }),
  );
  assert.equal(unavailable.text, "上游余额：不可用");

  const poolsOnly = providerBalanceSummary(
    entry({
      latest: okLatest({
        balance: { items: [] },
        quota: {
          pools: [
            percentPool({ id: "tokens_5h", window: "5h", used: 82, remaining: 18 }),
            percentPool({ id: "weekly", window: "weekly", used: 40, remaining: 60 }),
          ],
        },
      }),
    }),
  );
  assert.equal(poolsOnly.text, "套餐额度：5h 已用 82% · 周 已用 40%");
  const poolsSingleWindow = providerBalanceSummary(
    entry({
      latest: okLatest({
        balance: { items: [] },
        quota: { pools: [percentPool({ id: "tokens_week", window: "weekly", used: 10, remaining: 90 })] },
      }),
    }),
  );
  assert.equal(poolsSingleWindow.text, "套餐额度：周 已用 10%");
  assert.equal(poolsOnly.highestPool.usedPercent, 82);
  assert.equal(poolsOnly.empty, "balance");
  assert.equal(poolsOnly.tone, "warn");

  const bothEmpty = providerBalanceSummary(entry({ latest: okLatest() }));
  assert.equal(bothEmpty.kind, "ok");
  assert.equal(bothEmpty.empty, "all");
  assert.equal(bothEmpty.valueText, "没有余额数据");
  assert.ok(!bothEmpty.text.includes("undefined"));
  assert.ok(!bothEmpty.text.includes("NaN"));
  assert.ok(!bothEmpty.text.includes("¥0"));
});

test("UT-PANEL-02 状态文案、颜色映射与上次成功提示", () => {
  const never = providerBalanceSummary(entry());
  assert.equal(never.statusText, "未查询");
  assert.equal(never.tone, "neutral");

  const ok = providerBalanceSummary(entry({ latest: okLatest({ balance: { items: [cnyItem()] } }) }));
  assert.equal(ok.statusText, "已查询");
  assert.equal(ok.tone, "ok");

  const zero = providerBalanceSummary(entry({ latest: okLatest({ balance: { items: [cnyItem({ remaining: "0" })] } }) }));
  assert.equal(zero.kind, "ok");
  assert.equal(zero.tone, "warn");

  const error = providerBalanceSummary(
    entry({
      latest: okLatest({ status: "error", error_code: "balance_timeout", balance: { items: [] } }),
      last_success_at: "2026-12-22T10:00:00Z",
    }),
  );
  assert.equal(error.kind, "error");
  assert.equal(error.statusText, "查询失败");
  assert.equal(error.tone, "bad");
  assert.equal(error.text, "最近查询失败：" + ERROR_TEXT.balance_timeout);
  assert.ok(error.detail.includes("上次成功"));
  assert.ok(error.detail.includes(formatTimestamp("2026-12-22T10:00:00Z")));

  const errorNoHistory = providerBalanceSummary(
    entry({ latest: okLatest({ status: "error", error_code: "balance_timeout" }) }),
  );
  assert.equal(errorNoHistory.detail, null);

  const unsupported = providerBalanceSummary(
    entry({ support: "unsupported", unsupported_reason: "requires_admin_key", latest: null }),
  );
  assert.equal(unsupported.kind, "unsupported");
  assert.equal(unsupported.statusText, "不支持");
  assert.equal(unsupported.tone, "muted");
  assert.ok(unsupported.text.includes("管理员密钥"));
});

test("UT-PANEL-03 关注项判定与稳定排序：失败 > 余额不足 > 额度高", () => {
  const entries = [
    entry({
      provider_id: "p-quota",
      provider_name: "额度高",
      latest: okLatest({
        balance: { items: [cnyItem({ remaining: "10" })] },
        quota: { pools: [percentPool({ used: 80, remaining: 20 })] },
      }),
    }),
    entry({ provider_id: "p-never", provider_name: "未查询" }),
    entry({
      provider_id: "p-zero",
      provider_name: "余额不足",
      latest: okLatest({ balance: { items: [cnyItem({ remaining: "0" })] } }),
    }),
    entry({
      provider_id: "p-error",
      provider_name: "失败",
      latest: okLatest({ status: "error", error_code: "balance_unreachable" }),
      last_success_at: "2026-12-22T10:00:00Z",
    }),
    entry({
      provider_id: "p-ok",
      provider_name: "正常",
      latest: okLatest({
        balance: { items: [cnyItem({ remaining: "99" })] },
        quota: { pools: [percentPool({ used: 79.9, remaining: 20.1 })] },
      }),
    }),
    entry({
      provider_id: "p-neg",
      provider_name: "负数",
      latest: okLatest({ balance: { items: [cnyItem({ currency: "USD", remaining: "-0.5" })] } }),
    }),
    entry({
      provider_id: "p-limit",
      provider_name: "绝对额度",
      latest: okLatest({
        quota: { pools: [{ id: "tokens", window: "5h", unit: "tokens", limit: 100, used: 80, remaining: 20 }] },
      }),
    }),
  ];
  const attention = collectAttention(entries);
  assert.deepEqual(
    attention.map((item) => item.providerId + ":" + item.reason),
    [
      "p-error:error",
      "p-neg:zero_balance",
      "p-zero:zero_balance",
      "p-limit:quota_high",
      "p-quota:quota_high",
    ],
  );
  assert.ok(attention[0].text.includes("连不上"));
  assert.ok(attention[0].detail.includes("上次成功"));
  assert.equal(attention[1].text, "余额不足：-$0.50");
  assert.equal(attention[1].severity, 1);
  assert.equal(attention[3].text, "5h 已用 80%");
  assert.equal(attention[3].severity, 2);
  assert.ok(!attention.some((item) => item.providerId === "p-never" || item.providerId === "p-ok"));

  const both = providerBalanceAttentions(
    entry({
      provider_id: "both",
      latest: okLatest({
        balance: { items: [cnyItem({ remaining: "0" })] },
        quota: { pools: [percentPool({ used: 95, remaining: 5 })] },
      }),
    }),
  );
  assert.deepEqual(
    both.map((item) => item.reason),
    ["zero_balance", "quota_high"],
  );
  assert.equal(providerBalanceAttentions(entry({ support: "unsupported" })).length, 0);
});

test("UT-PANEL-04 概览汇总计数与条目一致，空列表返回空态", () => {
  const entries = [
    entry({ provider_id: "a", latest: okLatest({ balance: { items: [cnyItem({ remaining: "10" })] } }) }),
    entry({ provider_id: "b", latest: okLatest({ balance: { items: [cnyItem({ remaining: "0" })] } }) }),
    entry({ provider_id: "c", latest: okLatest({ quota: { pools: [percentPool({ used: 85 })] } }) }),
    entry({ provider_id: "d", latest: okLatest({ status: "error", error_code: "balance_timeout" }) }),
    entry({ provider_id: "e" }),
    entry({ provider_id: "f", support: "unsupported", unsupported_reason: "requires_admin_key" }),
  ];
  const overview = overviewBalanceSummary(entries);
  assert.deepEqual(overview.counts, {
    total: 6,
    queried: 4,
    zeroBalance: 1,
    quotaHigh: 1,
    failed: 1,
    unsupported: 1,
    never: 1,
  });
  assert.equal(overview.attention.length, 3);
  assert.equal(overview.noQueries, false);
  assert.equal(overview.noAttention, false);
  assert.equal(overview.empty, false);
  assert.equal(
    overviewCountsText(overview.counts),
    "已查询 4 · 余额不足 1 · 额度 ≥80% 1 · 失败 1",
  );

  const empty = overviewBalanceSummary([]);
  assert.equal(empty.empty, true);
  assert.equal(empty.noQueries, true);
  assert.equal(empty.noAttention, true);
  assert.equal(empty.attention.length, 0);
  assert.deepEqual(empty.counts, {
    total: 0,
    queried: 0,
    zeroBalance: 0,
    quotaHigh: 0,
    failed: 0,
    unsupported: 0,
    never: 0,
  });
  assert.equal(overviewBalanceSummary(null).empty, true);

  const neverOnly = overviewBalanceSummary([entry({ provider_id: "x" })]);
  assert.equal(neverOnly.noQueries, true);
  assert.equal(neverOnly.noAttention, true);
});

test("UT-PANEL-05 订阅额度摘要：去重、最多 3 个、另 N 个、无额度池、未查询、失败", () => {
  const entries = [
    entry({
      provider_id: "p1",
      provider_name: "接入方一",
      latest: okLatest({
        quota: {
          pools: [
            percentPool({ id: "weekly", window: "weekly", used: 40, remaining: 60, reset_at: "2026-12-30T00:00:00Z" }),
            percentPool({ id: "tokens_5h", window: "5h", used: 82, remaining: 18, reset_at: "2026-12-23T07:00:00Z" }),
          ],
        },
      }),
    }),
    entry({ provider_id: "p2", provider_name: "接入方二", latest: okLatest({ balance: { items: [cnyItem()] }, quota: { pools: [] } }) }),
    entry({ provider_id: "p3", provider_name: "接入方三", latest: okLatest({ status: "error", error_code: "balance_timeout" }) }),
    entry({ provider_id: "p4", provider_name: "接入方四" }),
    entry({ provider_id: "p5", provider_name: "接入方五", support: "unsupported", unsupported_reason: "requires_admin_key" }),
  ];
  const summary = subscriptionQuotaSummary(["p1", "p1", "p2", "p3", "p4", "p5"], entries);
  assert.equal(summary.total, 5);
  assert.equal(summary.items.length, 3);
  assert.equal(summary.more, 2);
  assert.equal(summary.moreText, "另 2 个");
  assert.equal(summary.empty, false);

  const first = summary.items[0];
  assert.equal(first.providerId, "p1");
  assert.equal(first.kind, "ok");
  assert.equal(first.pools.length, 2);
  assert.equal(first.pools[0].window, "5h");
  assert.equal(first.pools[0].usedPercent, 82);
  assert.ok(first.pools[0].text.startsWith("5h 已用 82%"));
  assert.ok(first.pools[0].text.includes("重置 " + formatTimestamp("2026-12-23T07:00:00Z")));
  assert.equal(first.href, "/providers/p1");
  assert.ok(first.text.includes("5h 已用 82%"));
  assert.ok(first.text.includes("周 已用 40%"));

  assert.equal(summary.items[1].text, "无套餐额度");
  assert.equal(summary.items[2].text, "查询失败");

  const more = subscriptionQuotaSummary(["p4", "p5"], entries);
  assert.equal(more.items[0].text, "未查询");
  assert.ok(more.items[1].text.includes("不支持"));
  assert.equal(more.moreText, "");

  const limited = subscriptionQuotaSummary(["p1", "p2", "p3", "p4"], entries, 2);
  assert.equal(limited.items.length, 2);
  assert.equal(limited.more, 2);
  assert.equal(limited.moreText, "另 2 个");

  const empty = subscriptionQuotaSummary([], entries);
  assert.equal(empty.empty, true);
  assert.equal(empty.total, 0);
  assert.equal(empty.moreText, "");
});

test("UT-PANEL-06 缺字段容错，不出现 NaN / undefined / 假 0", () => {
  const badInputs = [
    null,
    undefined,
    {},
    { support: "supported" },
    { support: "unsupported" },
    { latest: {} },
    { latest: { status: "ok" } },
    { latest: { status: "ok", balance: null, quota: null } },
    { latest: { status: "error" } },
    { latest: { status: "error", error_code: null } },
    { latest: { status: "weird" } },
    { latest: { status: "ok", balance: { items: [{ currency: "CNY" }] } } },
  ];
  for (const input of badInputs) {
    const summary = providerBalanceSummary(input);
    assert.ok(["never", "ok", "error", "unsupported"].includes(summary.kind));
    assert.ok(!summary.text.includes("undefined"), JSON.stringify(input));
    assert.ok(!summary.text.includes("NaN"), JSON.stringify(input));
    assert.ok(!summary.valueText.includes("undefined"), JSON.stringify(input));
    assert.ok(!summary.valueText.includes("NaN"), JSON.stringify(input));
    assert.equal(typeof summary.statusText, "string");
    assert.equal(typeof summary.detail === "string" || summary.detail === null, true);
    assert.ok(Array.isArray(summary.attentions));
  }
  assert.equal(providerBalanceSummary(null).kind, "never");
  assert.equal(providerBalanceSummary({ latest: {} }).kind, "error");
  assert.equal(providerBalanceSummary({ latest: { status: "ok" } }).empty, "all");
  assert.equal(providerBalanceSummary({ latest: { status: "error" } }).text, "最近查询失败：" + ERROR_TEXT.balance_error);
  assert.equal(providerBalanceSummary({ support: "unsupported" }).kind, "unsupported");
  assert.equal(providerBalanceSummary({ latest: { status: "ok", balance: { items: [{ currency: "CNY" }] } } }).valueText, "—");

  const overview = overviewBalanceSummary([{}, { latest: null }, { support: "unsupported" }, { latest: { status: "error" } }]);
  assert.equal(overview.counts.total, 4);
  assert.ok(!overviewCountsText(overview.counts).includes("undefined"));
  assert.ok(!overviewCountsText(overview.counts).includes("NaN"));

  const quota = subscriptionQuotaSummary(["missing"], [{ provider_id: "missing" }]);
  assert.equal(quota.items[0].text, "未查询");
  assert.ok(!quota.items[0].text.includes("undefined"));
  assert.deepEqual(subscriptionQuotaSummary(["missing"], null).items[0].pools, []);
});

test("UT-PANEL-07 权限辅助：无 provider_balance.read 不渲染不请求", () => {
  assert.equal(PROVIDER_BALANCE_ACTION, "provider_balance.read");
  const allowed = canReadProviderBalance((action) => action === "provider_balance.read");
  assert.equal(allowed, true);
  const denied = canReadProviderBalance((action) => action === "config.read");
  assert.equal(denied, false);
  assert.equal(canReadProviderBalance(() => false), false);
  assert.equal(summaryPanelShouldRender((action) => action === "provider_balance.read"), true);
  assert.equal(summaryPanelShouldRender(() => false), false);
});

test("UT-PANEL-08 时间与多币种：相对/绝对抓取时间，摘要与详情排序一致", () => {
  const iso = "2026-12-23T02:00:00Z";
  const now = Date.parse(iso) + 45 * 60 * 1000;
  const fetched = formatFetchedAt(iso, now);
  assert.ok(fetched.includes("抓取于 "));
  assert.ok(fetched.includes(localStamp(iso)));
  assert.ok(fetched.includes("45 分钟前"));

  const items = [
    cnyItem({ currency: "USD", remaining: "3.00" }),
    cnyItem({ currency: "CNY", remaining: "12.34" }),
    cnyItem({ currency: "EUR", remaining: "8.00" }),
  ];
  const sorted = sortBalanceItems(items);
  const summary = providerBalanceSummary(entry({ latest: okLatest({ balance: { items } }) }));
  assert.equal(summary.valueText, "¥12.34 等 3 种");
  assert.deepEqual(
    summary.balanceItems.map((item) => item.currency),
    sorted.map((item) => item.currency),
  );
  assert.deepEqual(
    summary.balanceItems.map((item) => item.currency),
    ["CNY", "EUR", "USD"],
  );

  assert.equal(balanceTypeLabel("wallet"), "钱包余额");
  assert.equal(balanceTypeLabel("credits"), "额度");
  assert.equal(poolWindowLabel("5h"), "5h");
  assert.equal(poolWindowLabel("weekly"), "周");
  assert.equal(poolWindowLabel("daily"), "日");
  assert.equal(poolWindowLabel("month"), "月");
  assert.equal(poolWindowLabel("month_total"), "月总额度");
  assert.equal(poolWindowLabel("month_code"), "月编程额度");
  assert.equal(poolWindowLabel(""), "额度");

  const pool = percentPool({ used: 82, remaining: 18, reset_at: "2026-12-23T07:00:00Z" });
  assert.equal(poolUsageText(pool), "5h 已用 82%");
  assert.equal(quotaPoolSummaryText(pool), "5h 已用 82% · 重置 " + formatTimestamp("2026-12-23T07:00:00Z"));
  assert.equal(highestUsedPool([percentPool({ used: 10 }), percentPool({ id: "w", window: "weekly", used: 60 })]).pool.id, "w");

  const snap = {
    id: "s1",
    status: "ok",
    fetched_at: "2026-12-23T02:00:00Z",
    adapter: "deepseek_balance",
    error_code: null,
    balance: { items: [cnyItem()] },
    quota: { pools: [percentPool({ used: 82 })] },
  };
  assert.equal(historySnapshotBalanceText(snap), "¥12.34");
  assert.equal(historySnapshotQuotaText(snap), "5h 已用 82%");
  assert.equal(historySnapshotBalanceText({ status: "error", balance: { items: [] } }), "—");
  assert.equal(historySnapshotQuotaText({ status: "error" }), "—");
});


test("UT-PANEL-09 自动刷新判定：仅支持类且缺失或超过 5 分钟的快照进入刷新", () => {
  const now = Date.parse("2026-12-23T10:00:00Z");
  const at = (minutesAgo) => new Date(now - minutesAgo * 60e3).toISOString();
  const fresh = entry({ provider_id: "fresh", latest: okLatest({ fetched_at: at(4) }) });
  const old = entry({ provider_id: "old", latest: okLatest({ fetched_at: at(5) }) });
  const never = entry({ provider_id: "never", latest: null });
  const badTime = entry({ provider_id: "bad-time", latest: okLatest({ fetched_at: "not-a-time" }) });
  const errorOld = entry({
    provider_id: "error-old",
    support: "experimental",
    latest: okLatest({ status: "error", error_code: "balance_timeout", fetched_at: at(6) }),
  });
  const errorFresh = entry({
    provider_id: "error-fresh",
    latest: okLatest({ status: "error", error_code: "balance_timeout", fetched_at: at(1) }),
  });
  const unsupported = entry({ provider_id: "unsupported", support: "unsupported", latest: null });
  const unknown = entry({ provider_id: "unknown", support: "unknown", latest: null });

  assert.equal(AUTO_REFRESH_STALE_MS, 5 * 60 * 1000);
  assert.equal(AUTO_REFRESH_CHUNK_SIZE, 100);
  assert.equal(isBalanceEntryStale(fresh, now), false);
  assert.equal(isBalanceEntryStale(old, now), true);
  assert.equal(isBalanceEntryStale(never, now), true);
  assert.equal(isBalanceEntryStale(badTime, now), true);
  assert.equal(isBalanceEntryStale(errorOld, now), true);
  assert.equal(isBalanceEntryStale(errorFresh, now), false);
  assert.equal(isBalanceEntryStale(unsupported, now), false);
  assert.equal(isBalanceEntryStale(unknown, now), false);
  assert.equal(isBalanceEntryStale(null, now), false);
  assert.deepEqual(
    staleBalanceProviderIds([fresh, old, never, old, unsupported, unknown, errorOld, errorFresh], now),
    ["old", "never", "error-old"],
  );
  assert.deepEqual(staleBalanceProviderIds(null, now), []);

  assert.deepEqual(chunkProviderIds(["a", "a", "", "b", "c"], 2), [["a", "b"], ["c"]]);
  assert.deepEqual(chunkProviderIds(Array.from({ length: 205 }, (_, i) => "p" + i)).map((chunk) => chunk.length), [100, 100, 5]);
  assert.deepEqual(chunkProviderIds(null), []);
});

test("UT-PANEL-10 打开页面自动刷新：过期时批量查询后重读，新鲜时不查询", async () => {
  const originalFetch = globalThis.fetch;
  try {
    const makeLatest = (fresh) => ({
      providers: [
        {
          provider_id: "p1",
          provider_name: "P1",
          support: "supported",
          latest: fresh
            ? { status: "ok", fetched_at: new Date().toISOString(), error_code: null, balance: { items: [] }, quota: { pools: [] } }
            : null,
        },
      ],
    });
    const calls = [];
    let latestCount = 0;
    globalThis.fetch = async (input, init = {}) => {
      const url = typeof input === "string" ? input : input.url;
      calls.push({ url, method: init.method ?? "GET", body: init.body ? JSON.parse(String(init.body)) : null });
      if (url.includes("/api/providers/balances/latest")) {
        latestCount += 1;
        return new Response(JSON.stringify(makeLatest(latestCount > 1)), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/providers/balances/query")) {
        return new Response(
          JSON.stringify({
            ok: true,
            queried_at: new Date().toISOString(),
            summary: { total: 1, ok: 1, unsupported: 0, error: 0 },
            results: [{ provider_id: "p1", ok: true, status: "ok", fetched_at: new Date().toISOString() }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error("unexpected request: " + url);
    };
    const updates = [];
    const refreshing = [];
    const result = await fetchProviderBalanceLatestWithAutoRefresh(undefined, {
      onUpdate: (data) => updates.push(data),
      onRefreshingChange: (value) => refreshing.push(value),
    });
    assert.equal(result.kind, "ok");
    assert.equal(updates.length, 2);
    assert.deepEqual(refreshing, [true, false]);
    assert.equal(calls.filter((item) => item.url.includes("/balances/latest")).length, 2);
    const batch = calls.filter((item) => item.url.endsWith("/api/providers/balances/query"));
    assert.equal(batch.length, 1);
    assert.equal(batch[0].method, "POST");
    assert.deepEqual(batch[0].body, { refresh: false, provider_ids: ["p1"] });

    calls.length = 0;
    latestCount = 1;
    globalThis.fetch = async (input, init = {}) => {
      const url = typeof input === "string" ? input : input.url;
      calls.push({ url, method: init.method ?? "GET" });
      if (url.includes("/api/providers/balances/latest")) {
        return new Response(JSON.stringify(makeLatest(true)), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      throw new Error("unexpected request: " + url);
    };
    const freshUpdates = [];
    const freshResult = await fetchProviderBalanceLatestWithAutoRefresh(undefined, {
      onUpdate: (data) => freshUpdates.push(data),
    });
    assert.equal(freshResult.kind, "ok");
    assert.equal(freshUpdates.length, 1);
    assert.equal(calls.length, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("错误文案解析：从响应体提取 error / status / gateway_status", () => {
  assert.equal(balanceErrorText({ error: "balance_http_error", status: 429 }), "上游余额接口返回错误（HTTP 429）");
  assert.equal(balanceErrorText({ error: "balance_history_not_ready" }), ERROR_TEXT.balance_history_not_ready);
  assert.equal(balanceErrorText({ error: "forbidden", message: "无权限" }), "没有权限查询上游余额");
  assert.equal(balanceErrorText({ message: "服务端说明" }, 500), "服务端说明");
  assert.equal(balanceErrorText({ error: "custom_code" }, 400), "余额查询失败（custom_code）");
  assert.equal(balanceErrorText({}, 403), "没有权限查询上游余额");
  assert.equal(balanceErrorText({}, 500), "余额查询失败（HTTP 500）");
  assert.equal(balanceErrorText(null), "余额查询失败");
});

test("UT-FE-13 #189 模板声明驱动支持/实验性/不支持与失败不显示假 0", () => {
  assert.deepEqual(presetBalanceSupport({ balance: {} }), { support: "unsupported", reason: "no_adapter" });
  assert.deepEqual(presetBalanceSupport({ balance: { status: "future_mode" } }), {
    support: "unsupported",
    reason: "no_adapter",
  });
  assert.deepEqual(presetBalanceSupport({ balance: { status: "unsupported", reason: "custom_required" } }), {
    support: "unsupported",
    reason: "custom_required",
  });

  const experimental = providerBalanceSummary(
    entry({ support: "experimental", latest: okLatest({ balance: { items: [cnyItem()] } }) }),
  );
  assert.equal(experimental.support, "experimental");
  assert.equal(experimental.kind, "ok");
  assert.ok(experimental.text.includes("12.34"));
  assert.match(experimentalLabel(true), /实验性/);

  const unsupported = providerBalanceSummary(
    entry({ support: "unsupported", unsupported_reason: "no_adapter", latest: null }),
  );
  assert.equal(unsupported.kind, "unsupported");
  assert.equal(unsupported.valueText, "这个模板没有声明余额能力");
  assert.ok(unsupported.text.includes("这个模板没有声明余额能力"));
  assert.ok(!unsupported.valueText.includes("0.00"));

  const failed = providerBalanceSummary(
    entry({
      latest: okLatest({
        status: "error",
        error_code: "balance_parse_failed",
        balance: { items: [] },
        quota: { pools: [] },
      }),
    }),
  );
  assert.equal(failed.kind, "error");
  assert.equal(failed.balanceItems.length, 0);
  assert.equal(failed.valueText, errorText("balance_parse_failed"));
  assert.ok(!failed.valueText.includes("0.00"));
});

test("#184 页面批量查询请求携带所选子集，空选省略 provider_ids", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    calls.push({ url, method: init.method ?? "GET", body: init.body ? JSON.parse(init.body) : null });
    return new Response(
      JSON.stringify({
        ok: true,
        queried_at: "2026-12-31T12:00:00Z",
        summary: { total: 2, ok: 1, unsupported: 1, error: 0 },
        results: [
          { provider_id: "a-ok", ok: true, status: "ok", fetched_at: "2026-12-31T11:59:00Z" },
          { provider_id: "b-openai", ok: true, status: "unsupported", reason: "requires_admin_key" },
        ],
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  };
  try {
    const subset = await fetchProviderBalances({ providerIds: ["a-ok", "b-openai"], refresh: true });
    assert.equal(subset.kind, "ok");
    assert.equal(subset.data.queried_at, "2026-12-31T12:00:00Z");
    assert.equal(subset.data.results.length, 2);
    assert.equal(calls[0].url.endsWith("/api/providers/balances/query"), true);
    assert.deepEqual(calls[0].body, { refresh: true, provider_ids: ["a-ok", "b-openai"] });

    calls.length = 0;
    await fetchProviderBalances({ providerIds: [], refresh: false });
    assert.deepEqual(calls[0].body, { refresh: false });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("#184 批量对话框：页面传入接入方清单、子集多选、空选禁用与逐项最近查询时间", () => {
  const dialog = readFileSync(new URL("../../src/components/app/ProviderBalanceBatchDialog.tsx", import.meta.url), "utf8");
  const page = readFileSync(new URL("../../src/pages/Providers.tsx", import.meta.url), "utf8");
  // 页面把已加载的接入方清单（编号与名称）传给对话框，不额外请求列表接口
  assert.match(page, /<ProviderBalanceBatchDialog[\s\S]*?providers=\{/, "Providers.tsx 应向批量对话框传入 providers 清单");
  assert.doesNotMatch(dialog, /fetch\([^)]*\/api\/providers(?!\/balances)/, "批量对话框不应额外请求接入方清单");
  // 固定 providerIds 入参保留，供只在指定子集内使用的调用方
  assert.match(dialog, /providerIds\??:\s*string\[\]/, "对话框应保留固定 providerIds 入参");
  // 多选控件与执行按钮
  assert.match(dialog, /type=["']checkbox["']/, "对话框应渲染接入方多选复选框");
  assert.match(dialog, /provider-balance-batch-option/, "多选选项需要 data-testid=provider-balance-batch-option");
  assert.match(dialog, /data-provider-id=/, "多选选项需要 data-provider-id");
  assert.match(dialog, /查询所选/, "对话框需要「查询所选」按钮（缓存优先）");
  assert.match(dialog, /provider-balance-batch-query-selected/, "「查询所选」需要 data-testid=provider-balance-batch-query-selected");
  // 空选禁用并提示
  assert.match(dialog, /至少选择一个接入方/, "空选时需提示「至少选择一个接入方」");
  assert.match(dialog, /provider-balance-batch-empty-hint/, "空选提示需要 data-testid=provider-balance-batch-empty-hint");
  assert.match(dialog, /disabled=/, "空选时执行按钮应禁用");
  // 失败项与不支持项逐项展示本次批量 queried_at；不支持项注明没有调用上游
  assert.match(dialog, /queried_at/, "失败项与不支持项应使用本次批量 queried_at 展示最近查询时间");
  assert.match(dialog, /没有调用上游/, "不支持项应注明没有调用上游");
});
