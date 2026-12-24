/** M2.6 上游余额与额度查询：类型、接口封装与纯函数。
 *
 *  口径：只处理管理面接口投影后的白名单字段（余额项 / 额度池 / 错误码），
 *  不拼装上游地址、密钥或原始响应；与 `ProviderBalanceDialog`、摘要面板、
 *  历史趋势组件共用同一套格式化与关注项判定。
 */

export const PROVIDER_BALANCE_ACTION = "provider_balance.read";

const BASE = (import.meta as { env?: Record<string, string> }).env?.VITE_ADMIN_API_BASE ?? "";

// ── 类型 ──────────────────────────────────────────────────────────────────

export type BalanceComponent = {
  name?: string | null;
  amount?: string | number | null;
};

export type ProviderBalanceItem = {
  type?: string | null;
  currency?: string | null;
  remaining?: string | number | null;
  total?: string | number | null;
  used?: string | number | null;
  granted?: string | number | null;
  topped_up?: string | number | null;
  unlimited?: boolean | null;
  available?: boolean | null;
  components?: BalanceComponent[] | null;
};

export type ProviderQuotaPool = {
  id?: string | null;
  window?: string | null;
  unit?: string | null;
  limit?: number | string | null;
  used?: number | string | null;
  remaining?: number | string | null;
  reset_at?: string | null;
  unlimited?: boolean | null;
  state?: string | null;
};

export type ProviderBalancePayload = {
  items?: ProviderBalanceItem[] | null;
};

export type ProviderQuotaPayload = {
  pools?: ProviderQuotaPool[] | null;
};

export type ProviderBalanceResult = {
  provider_id?: string;
  provider_name?: string | null;
  enabled?: boolean;
  preset_id?: string | null;
  ok?: boolean;
  status?: "ok" | "unsupported" | string;
  adapter?: string | null;
  parser_version?: number | null;
  experimental?: boolean;
  fetched_at?: string | null;
  cached?: boolean;
  balance?: ProviderBalancePayload | null;
  quota?: ProviderQuotaPayload | null;
  reason?: string | null;
  error?: string | null;
  upstream_status?: number | null;
  history_recorded?: boolean;
};

export type ProviderBalanceErrorBody = {
  ok?: false;
  error?: string;
  provider_id?: string;
  provider_name?: string | null;
  enabled?: boolean;
  /** 上游 HTTP 状态（不是管理面状态）。 */
  status?: number;
  gateway_status?: number;
  message?: string;
  history_recorded?: boolean;
};

export type ProviderBalanceFetch<T> =
  | { kind: "ok"; data: T }
  | { kind: "error"; status?: number; code?: string; detail: string };

export type ProviderBalanceBatchItem = {
  provider_id: string;
  provider_name?: string | null;
  enabled?: boolean;
  preset_id?: string | null;
  ok?: boolean;
  status?: "ok" | "unsupported" | "error" | string;
  adapter?: string | null;
  parser_version?: number | null;
  experimental?: boolean;
  fetched_at?: string | null;
  cached?: boolean;
  balance?: ProviderBalancePayload | null;
  quota?: ProviderQuotaPayload | null;
  reason?: string | null;
  error?: string | null;
  upstream_status?: number | null;
  gateway_status?: number | null;
  history_recorded?: boolean;
};

export type ProviderBalanceBatchSummaryCounts = {
  total: number;
  ok: number;
  unsupported: number;
  error: number;
};

export type ProviderBalanceBatchResponse = {
  ok: true;
  queried_at: string;
  summary: ProviderBalanceBatchSummaryCounts;
  results: ProviderBalanceBatchItem[];
};

export type ProviderBalanceSnapshot = {
  id?: string;
  status?: "ok" | "error" | string;
  fetched_at?: string | null;
  adapter?: string | null;
  error_code?: string | null;
  balance?: ProviderBalancePayload | null;
  quota?: ProviderQuotaPayload | null;
};

export type BalanceTrendPoint = {
  fetched_at: string;
  remaining?: string | number | null;
  total?: string | number | null;
};

export type QuotaTrendPoint = {
  fetched_at: string;
  used?: number | null;
  remaining?: number | null;
  limit?: number | null;
};

export type BalanceTrendSeries = {
  currency?: string | null;
  type?: string | null;
  points?: BalanceTrendPoint[] | null;
};

export type QuotaTrendSeries = {
  pool_id?: string | null;
  window?: string | null;
  unit?: string | null;
  points?: QuotaTrendPoint[] | null;
};

export type ProviderBalanceHistory = {
  sampled_at?: string;
  provider_id?: string;
  range?: string;
  from?: string | null;
  to?: string | null;
  retention?: { days?: number; max_per_provider?: number } | null;
  snapshots?: ProviderBalanceSnapshot[] | null;
  trend?: {
    balance_series?: BalanceTrendSeries[] | null;
    quota_series?: QuotaTrendSeries[] | null;
  } | null;
  truncated?: boolean;
};

export type ProviderBalanceLatestSnapshot = {
  status?: "ok" | "error" | string;
  fetched_at?: string | null;
  error_code?: string | null;
  balance?: ProviderBalancePayload | null;
  quota?: ProviderQuotaPayload | null;
};

export type ProviderBalanceLatestEntry = {
  provider_id: string;
  provider_name?: string | null;
  preset_id?: string | null;
  enabled?: boolean;
  support?: "supported" | "experimental" | "unsupported" | "unknown" | string;
  unsupported_reason?: string | null;
  latest?: ProviderBalanceLatestSnapshot | null;
  last_success_at?: string | null;
};

export type ProviderBalanceLatestResponse = {
  sampled_at?: string;
  providers: ProviderBalanceLatestEntry[];
};

export type ProviderBalanceSupport = "supported" | "experimental" | "unsupported" | "unknown";

// 打开页面自动刷新：只刷新支持 / 实验性模板中缺失或超过 5 分钟的快照。
export const AUTO_REFRESH_STALE_MS = 5 * 60 * 1000;
export const AUTO_REFRESH_CHUNK_SIZE = 100;

export function isBalanceEntryStale(
  entry: ProviderBalanceLatestEntry | null | undefined,
  now: number = Date.now(),
  staleMs: number = AUTO_REFRESH_STALE_MS,
): boolean {
  if (!entry || typeof entry !== "object") return false;
  const support = typeof entry.support === "string" ? entry.support : "";
  if (support !== "supported" && support !== "experimental") return false;
  const latest = entry.latest && typeof entry.latest === "object" ? entry.latest : null;
  const fetchedAt = typeof latest?.fetched_at === "string" ? latest.fetched_at.trim() : "";
  if (!fetchedAt) return true;
  const time = Date.parse(fetchedAt);
  if (Number.isNaN(time)) return true;
  return now - time >= staleMs;
}

export function staleBalanceProviderIds(
  entries: ReadonlyArray<ProviderBalanceLatestEntry | null | undefined> | null | undefined,
  now: number = Date.now(),
  staleMs: number = AUTO_REFRESH_STALE_MS,
): string[] {
  if (!Array.isArray(entries)) return [];
  const seen = new Set<string>();
  const ids: string[] = [];
  for (const entry of entries) {
    if (!entry || typeof entry !== "object") continue;
    const id = typeof entry.provider_id === "string" ? entry.provider_id.trim() : "";
    if (!id || seen.has(id)) continue;
    if (!isBalanceEntryStale(entry, now, staleMs)) continue;
    seen.add(id);
    ids.push(id);
  }
  return ids;
}

export function chunkProviderIds(ids: ReadonlyArray<string> | null | undefined, size: number = AUTO_REFRESH_CHUNK_SIZE): string[][] {
  if (!Array.isArray(ids) || ids.length === 0) return [];
  const limit = Number.isFinite(size) && size >= 1 ? Math.floor(size) : AUTO_REFRESH_CHUNK_SIZE;
  const cleaned: string[] = [];
  const seen = new Set<string>();
  for (const raw of ids) {
    const id = typeof raw === "string" ? raw.trim() : "";
    if (!id || seen.has(id)) continue;
    seen.add(id);
    cleaned.push(id);
  }
  const chunks: string[][] = [];
  for (let index = 0; index < cleaned.length; index += limit) {
    chunks.push(cleaned.slice(index, index + limit));
  }
  return chunks;
}

export type ProviderBalanceLatestAutoOptions = {
  staleMs?: number;
  now?: number;
  onUpdate?: (data: ProviderBalanceLatestResponse) => void;
  onRefreshingChange?: (refreshing: boolean) => void;
};

// ── 错误码与原因文案 ──────────────────────────────────────────────────────

export const ERROR_TEXT: Record<string, string> = {
  invalid_provider_id: "接入方编号只能用 1-64 位小写字母、数字、- 和 _",
  invalid_provider_ids: "接入方编号列表不合法：需为 1-100 个合法编号",
  invalid_history_query: "历史查询参数不合法：range 仅支持 7d / 30d / 90d，limit 为 1-500",
  invalid_request: "请求体不是合法 JSON 对象或 refresh 不是布尔值",
  registry_not_configured: "管理面没有接登记库",
  registry_unreadable: "登记库读不了",
  provider_not_found: "没有这个接入方",
  admin_token_not_configured: "管理面没配置网关令牌",
  admin_surface_disabled: "网关管理面未启用",
  gateway_auth_failed: "网关拒绝了管理面令牌",
  gateway_unreachable: "网关不可达",
  gateway_invalid_json: "网关返回格式不对",
  gateway_http_error: "网关返回错误",
  balance_history_not_ready: "历史快照表还没准备好",
  credential_unavailable: "凭证不可用：确认密钥已入库，且网关总钥匙配置正确",
  balance_unreachable: "上游余额接口连不上",
  balance_timeout: "上游余额接口超时",
  balance_http_error: "上游余额接口返回错误",
  balance_response_too_large: "上游余额响应过大",
  balance_invalid_json: "上游余额接口返回的不是 JSON",
  balance_parse_failed: "上游余额响应解析失败",
  balance_config_invalid: "余额查询模板配置不合法",
  balance_error: "上游余额查询失败",
  gateway_endpoint_missing: "网关版本较旧，还没有余额查询接口",
  presets_unavailable: "暂时读不到网关模板目录",
  no_adapter: "这个模板没有声明余额能力",
  unknown_preset: "接入方模板不存在",
  no_active_plan: "当前没有有效套餐",
  requires_admin_key: "需要管理员密钥才能查询",
  requires_cloud_credentials: "需要云账号凭证才能查询",
  no_public_api: "上游没有公开余额接口",
  inference_key_not_accepted: "推理密钥不能查询余额",
  custom_required: "自定义接入方需要自行实现余额查询",
  unsupported: "模板声明不支持余额查询",
  forbidden: "没有权限查询上游余额",
  unauthorized: "会话已失效，请重新登录",
};

export const UNSUPPORTED_REASON_TEXT: Record<string, string> = {
  unknown_preset: "接入方模板不存在",
  no_adapter: "这个模板没有声明余额能力",
  no_public_api: "上游没有公开余额接口",
  requires_admin_key: "需要管理员密钥才能查询",
  requires_cloud_credentials: "需要云账号凭证才能查询",
  inference_key_not_accepted: "推理密钥不能查询余额",
  custom_required: "自定义接入方需要自行实现余额查询",
  no_active_plan: "当前没有有效套餐",
  gateway_endpoint_missing: "网关版本较旧，还没有余额查询接口",
  presets_unavailable: "暂时读不到网关模板目录",
  unsupported: "模板声明不支持余额查询",
};

const SUPPORT_TEXT: Record<string, string> = {
  supported: "支持",
  experimental: "实验性支持",
  unsupported: "不支持",
  unknown: "能力未知",
};

export function supportLabel(support: string | null | undefined): string {
  const key = typeof support === "string" ? support : "";
  if (!key) return "能力未知";
  return SUPPORT_TEXT[key] ?? key;
}

export function errorText(code?: string | null, status?: number | null): string {
  const key = typeof code === "string" ? code.trim() : "";
  if (key === "balance_http_error" && typeof status === "number" && Number.isFinite(status)) {
    return "上游余额接口返回错误（HTTP " + status + "）";
  }
  if (key && ERROR_TEXT[key]) return ERROR_TEXT[key];
  if (key) return "余额查询失败（" + key + "）";
  if (typeof status === "number" && Number.isFinite(status)) return "余额查询失败（HTTP " + status + "）";
  return "余额查询失败";
}

export function unsupportedReasonText(reason?: string | null): string {
  const key = typeof reason === "string" ? reason.trim() : "";
  if (key && UNSUPPORTED_REASON_TEXT[key]) return UNSUPPORTED_REASON_TEXT[key];
  if (key && ERROR_TEXT[key]) return ERROR_TEXT[key];
  if (key) return "不支持查询上游余额（" + key + "）";
  return "不支持查询上游余额";
}

export function balanceErrorText(body: unknown, httpStatus?: number): string {
  const obj =
    body && typeof body === "object" && !Array.isArray(body)
      ? (body as Record<string, unknown>)
      : {};
  const code = typeof obj.error === "string" && obj.error.trim() ? obj.error.trim() : "";
  const upstreamStatus = toFiniteNumber(obj.status);
  if (code === "balance_http_error" && upstreamStatus !== null) {
    return "上游余额接口返回错误（HTTP " + upstreamStatus + "）";
  }
  if (code && ERROR_TEXT[code]) return ERROR_TEXT[code];
  if (typeof obj.message === "string" && obj.message.trim()) return obj.message.trim();
  if (code) return "余额查询失败（" + code + "）";
  if (httpStatus === 401) return "会话已失效，请重新登录";
  if (httpStatus === 403) return "没有权限查询上游余额";
  if (typeof httpStatus === "number" && Number.isFinite(httpStatus)) return "余额查询失败（HTTP " + httpStatus + "）";
  return "余额查询失败";
}

// ── 基础数值与格式化 ──────────────────────────────────────────────────────

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string") {
    const text = value.trim();
    if (!text) return null;
    const num = Number(text);
    return Number.isFinite(num) ? num : null;
  }
  return null;
}

export function currencyPrefix(currency?: string | null): string {
  const code = (currency ?? "").trim().toUpperCase();
  if (!code) return "";
  if (code === "CNY" || code === "RMB") return "¥";
  if (code === "USD") return "$";
  return code + " ";
}

type DecimalParts = { negative: boolean; intText: string; fracText: string };

function parseDecimal(raw: string): DecimalParts | null {
  const text = raw.trim();
  if (!/^[+-]?\d+(?:\.\d+)?$/.test(text)) return null;
  const negative = text.startsWith("-");
  const unsigned = text.replace(/^[+-]/, "");
  const dot = unsigned.indexOf(".");
  const intRaw = dot >= 0 ? unsigned.slice(0, dot) : unsigned;
  const fracRaw = dot >= 0 ? unsigned.slice(dot + 1) : "";
  const intText = intRaw.replace(/^0+(?=\d)/, "") || "0";
  return { negative, intText, fracText: fracRaw };
}

/** 十进制字符串按位四舍五入，不经过 float，大数不丢精度、不出现科学计数法。 */
function formatDecimalParts(parts: DecimalParts, minFrac: number, maxFrac: number): string {
  const scale = 10n ** BigInt(maxFrac);
  const fracDigits = (parts.fracText + "0".repeat(maxFrac + 1)).slice(0, maxFrac + 1);
  const numerator = BigInt(parts.intText) * 10n ** BigInt(maxFrac + 1) + BigInt(fracDigits);
  const rounded = (numerator + 5n) / 10n;
  const intPart = (rounded / scale).toString();
  let fracPart = (rounded % scale).toString().padStart(maxFrac, "0");
  while (fracPart.length > minFrac && fracPart.endsWith("0")) fracPart = fracPart.slice(0, -1);
  const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return fracPart ? grouped + "." + fracPart : grouped;
}

/** 金额文本：带币种前缀；空 / 非数字显示「—」，不伪造 0。 */
export function formatAmount(value: string | number | null | undefined, currency?: string | null): string {
  if (value === null || value === undefined) return "—";
  let raw: string;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    const abs = Math.abs(value);
    if (abs >= 1e21 || (abs !== 0 && abs < 1e-6)) {
      raw = value.toLocaleString("en-US", { maximumFractionDigits: 12, useGrouping: false });
    } else {
      raw = String(value);
    }
  } else if (typeof value === "string") {
    raw = value.trim();
  } else {
    return "—";
  }
  if (!raw) return "—";
  const parts = parseDecimal(raw);
  if (!parts) return "—";
  const body = formatDecimalParts(parts, 2, 6);
  const sign = parts.negative && body !== "0.00" ? "-" : "";
  return sign + currencyPrefix(currency) + body;
}

export function clampPercent(value: unknown): number | null {
  const num = toFiniteNumber(value);
  if (num === null) return null;
  const clamped = Math.min(100, Math.max(0, num));
  return Math.round(clamped * 10) / 10;
}

/** 百分比：clamp 到 0–100，最多一位小数；整数值不补 .0。 */
export function formatPercent(value: unknown): string {
  const clamped = clampPercent(value);
  if (clamped === null) return "—";
  return (Number.isInteger(clamped) ? String(clamped) : clamped.toFixed(1)) + "%";
}

export function cacheLabel(cached?: boolean | null): string {
  return cached === true ? "缓存结果" : "实时结果";
}

export function experimentalLabel(experimental?: boolean | null): string {
  return experimental === true ? "实验性适配器，余额口径可能随上游变化" : "";
}

export function balanceTypeLabel(type?: string | null): string {
  const key = (type ?? "").trim().toLowerCase();
  const labels: Record<string, string> = {
    wallet: "钱包余额",
    credits: "额度",
    granted: "赠金",
    grant: "赠金",
    cash: "现金",
    voucher: "代金券",
  };
  if (!key) return "余额";
  return labels[key] ?? key;
}

export function poolWindowLabel(window?: string | null): string {
  const raw = (window ?? "").trim();
  const key = raw.toLowerCase();
  if (!key) return "额度";
  if (key === "5h" || key === "5_hour" || key === "5_hours") return "5h";
  if (key === "weekly" || key === "week" || key === "7d") return "周";
  if (key === "daily" || key === "day" || key === "24h") return "日";
  if (key === "monthly" || key === "month") return "月";
  if (key === "month_total" || key === "monthly_total") return "月总额度";
  if (key === "month_code" || key === "monthly_code") return "月编程额度";
  if (key === "hourly" || key === "1h") return "小时";
  return raw;
}

// ── 时间 ──────────────────────────────────────────────────────────────────

export function formatTimestamp(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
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

export function formatRelativeTime(value: string | null | undefined, now: number = Date.now()): string {
  if (!value) return "—";
  const time = Date.parse(value);
  if (Number.isNaN(time)) return value;
  const diffMs = Math.max(0, now - time);
  const seconds = Math.floor(diffMs / 1000);
  if (seconds < 60) return "刚刚";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + " 分钟前";
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return hours + " 小时前";
  const days = Math.floor(hours / 24);
  if (days < 30) return days + " 天前";
  return formatTimestamp(value);
}

/** 抓取时间同时给出本地绝对时间与相对时间，列表和详情共用，避免口径不一。 */
export function formatFetchedAt(value: string | null | undefined, now: number = Date.now()): string {
  if (!value) return "—";
  const absolute = formatTimestamp(value);
  const relative = formatRelativeTime(value, now);
  if (relative === absolute) return "抓取于 " + absolute;
  return "抓取于 " + absolute + "（" + relative + "）";
}

// ── 余额项、额度池与排序 ──────────────────────────────────────────────────

export function balanceItemsOf(
  source: { balance?: ProviderBalancePayload | null } | null | undefined,
): ProviderBalanceItem[] {
  const items = source?.balance?.items;
  if (!Array.isArray(items)) return [];
  return items.filter((item): item is ProviderBalanceItem => Boolean(item && typeof item === "object"));
}

export function quotaPoolsOf(
  source: { quota?: ProviderQuotaPayload | null } | null | undefined,
): ProviderQuotaPool[] {
  const pools = source?.quota?.pools;
  if (!Array.isArray(pools)) return [];
  return pools.filter((pool): pool is ProviderQuotaPool => Boolean(pool && typeof pool === "object"));
}

function currencyRank(currency?: string | null): number {
  const code = (currency ?? "").trim().toUpperCase();
  if (code === "CNY" || code === "RMB") return 0;
  if (!code) return 2;
  return 1;
}

/** 多币种稳定排序：CNY 在前，其余按币种字母序，无币种垫底，同币种内按类型与原顺序。 */
export function sortBalanceItems<T extends ProviderBalanceItem>(
  items: ReadonlyArray<T | null | undefined> | null | undefined,
): T[] {
  const list = Array.isArray(items)
    ? items.filter((item): item is T => Boolean(item && typeof item === "object"))
    : [];
  return list
    .map((item, index) => ({ item, index }))
    .sort((a, b) => {
      const rankDiff = currencyRank(a.item.currency) - currencyRank(b.item.currency);
      if (rankDiff !== 0) return rankDiff;
      const ca = (a.item.currency ?? "").trim().toUpperCase();
      const cb = (b.item.currency ?? "").trim().toUpperCase();
      if (ca !== cb) return ca.localeCompare(cb);
      const ta = (a.item.type ?? "").trim();
      const tb = (b.item.type ?? "").trim();
      if (ta !== tb) return ta.localeCompare(tb);
      return a.index - b.index;
    })
    .map(({ item }) => item);
}

function windowRank(window?: string | null): number {
  const key = (window ?? "").trim().toLowerCase();
  if (key === "5h" || key === "5_hour" || key === "5_hours" || key === "hourly" || key === "1h") return 0;
  if (key === "daily" || key === "day" || key === "24h") return 1;
  if (key === "weekly" || key === "week" || key === "7d") return 2;
  if (key === "monthly" || key === "month" || key === "month_total" || key === "monthly_total") return 3;
  if (key === "month_code" || key === "monthly_code") return 4;
  if (!key) return 5;
  return 4;
}

export function sortQuotaPools<T extends ProviderQuotaPool>(
  pools: ReadonlyArray<T | null | undefined> | null | undefined,
): T[] {
  const list = Array.isArray(pools)
    ? pools.filter((pool): pool is T => Boolean(pool && typeof pool === "object"))
    : [];
  return list
    .map((pool, index) => ({ pool, index }))
    .sort((a, b) => {
      const rankDiff = windowRank(a.pool.window) - windowRank(b.pool.window);
      if (rankDiff !== 0) return rankDiff;
      const ia = a.pool.id ?? "";
      const ib = b.pool.id ?? "";
      if (ia !== ib) return ia.localeCompare(ib);
      return a.index - b.index;
    })
    .map(({ pool }) => pool);
}

export function poolUsedPercent(pool: ProviderQuotaPool | null | undefined): number | null {
  if (!pool || typeof pool !== "object") return null;
  const unit = (pool.unit ?? "").trim().toLowerCase();
  const used = toFiniteNumber(pool.used);
  const remaining = toFiniteNumber(pool.remaining);
  const limit = toFiniteNumber(pool.limit);
  if (unit === "%") {
    if (used !== null) return clampPercent(used);
    if (remaining !== null) return clampPercent(100 - remaining);
    return null;
  }
  if (used !== null && limit !== null && limit > 0) return clampPercent((used / limit) * 100);
  if (used !== null && remaining !== null) {
    const total = used + remaining;
    if (total > 0) return clampPercent((used / total) * 100);
  }
  if (remaining !== null && limit !== null && limit > 0) return clampPercent(100 - (remaining / limit) * 100);
  return null;
}

export function poolRemainingPercent(pool: ProviderQuotaPool | null | undefined): number | null {
  if (!pool || typeof pool !== "object") return null;
  const unit = (pool.unit ?? "").trim().toLowerCase();
  const used = toFiniteNumber(pool.used);
  const remaining = toFiniteNumber(pool.remaining);
  const limit = toFiniteNumber(pool.limit);
  if (unit === "%") {
    if (remaining !== null) return clampPercent(remaining);
    if (used !== null) return clampPercent(100 - used);
    return null;
  }
  if (remaining !== null && limit !== null && limit > 0) return clampPercent((remaining / limit) * 100);
  if (used !== null && remaining !== null) {
    const total = used + remaining;
    if (total > 0) return clampPercent((remaining / total) * 100);
  }
  const usedPercent = poolUsedPercent(pool);
  return usedPercent === null ? null : clampPercent(100 - usedPercent);
}

export type ProviderBalancePoolState = "ok" | "high" | "exhausted" | "unlimited" | "unknown";

export const POOL_STATE_TEXT: Record<ProviderBalancePoolState, string> = {
  ok: "正常",
  high: "偏高",
  exhausted: "已用尽",
  unlimited: "无限",
  unknown: "未知",
};

export function poolState(pool: ProviderQuotaPool | null | undefined): ProviderBalancePoolState {
  if (!pool || typeof pool !== "object") return "unknown";
  if (pool.unlimited === true) return "unlimited";
  const remaining = toFiniteNumber(pool.remaining);
  const used = poolUsedPercent(pool);
  if (remaining !== null && remaining <= 0) return "exhausted";
  if (used !== null && used >= 100) return "exhausted";
  if (pool.state === "exhausted") return "exhausted";
  if (used !== null && used >= 80) return "high";
  if (used === null) return "unknown";
  return "ok";
}

export function poolUsageText(pool: ProviderQuotaPool | null | undefined): string {
  if (!pool || typeof pool !== "object") return "额度使用率 —";
  const label = poolWindowLabel(pool.window);
  if (pool.unlimited === true) return label + " 无限";
  const used = poolUsedPercent(pool);
  if (used !== null) return label + " 已用 " + formatPercent(used);
  const remaining = poolRemainingPercent(pool);
  if (remaining !== null) return label + " 剩余 " + formatPercent(remaining);
  return label + " 使用率 —";
}

export function quotaPoolSummaryText(pool: ProviderQuotaPool | null | undefined): string {
  const parts = [poolUsageText(pool)];
  if (pool && typeof pool === "object" && typeof pool.reset_at === "string" && pool.reset_at) {
    parts.push("重置 " + formatTimestamp(pool.reset_at));
  }
  return parts.join(" · ");
}

export type HighestUsedPool = {
  pool: ProviderQuotaPool;
  usedPercent: number | null;
  text: string;
};

/** 已用百分比最高的额度池；并列按窗口顺序，无法算百分比时退回无限 / 首个池。 */
export function highestUsedPool(
  pools: ReadonlyArray<ProviderQuotaPool | null | undefined> | null | undefined,
): HighestUsedPool | null {
  const list = sortQuotaPools(pools);
  if (list.length === 0) return null;
  const withUsage = list
    .map((pool, index) => ({ pool, usedPercent: poolUsedPercent(pool), index }))
    .filter((item) => item.usedPercent !== null)
    .sort((a, b) => (b.usedPercent as number) - (a.usedPercent as number) || a.index - b.index);
  if (withUsage.length > 0) {
    const top = withUsage[0];
    return { pool: top.pool, usedPercent: top.usedPercent, text: poolUsageText(top.pool) };
  }
  const unlimited = list.find((pool) => pool.unlimited === true);
  if (unlimited) return { pool: unlimited, usedPercent: null, text: poolWindowLabel(unlimited.window) + " 无限" };
  return { pool: list[0], usedPercent: null, text: poolUsageText(list[0]) };
}

export type BalanceEmptyState = "all" | "balance" | "quota" | null;

/** 空态标记：all=余额与额度都空，balance=没有余额项，quota=没有额度池，null=都有。 */
export function balanceEmptyState(
  source: { balance?: ProviderBalancePayload | null; quota?: ProviderQuotaPayload | null } | null | undefined,
): BalanceEmptyState {
  const hasBalance = balanceItemsOf(source).length > 0;
  const hasQuota = quotaPoolsOf(source).length > 0;
  if (!hasBalance && !hasQuota) return "all";
  if (!hasBalance) return "balance";
  if (!hasQuota) return "quota";
  return null;
}

// ── 模板能力与权限辅助 ────────────────────────────────────────────────────

export type PresetBalanceLike = {
  status?: string | null;
  reason?: string | null;
  adapter?: string | null;
  experimental?: boolean | null;
  parser_version?: number | null;
  currency_hint?: string | null;
};

export type PresetBalanceHost = { balance?: PresetBalanceLike | null } | null | undefined;

export type PresetBalanceSupport = {
  support: "supported" | "experimental" | "unsupported";
  reason: string | null;
};

/** 模板缺 balance 字段按不支持（no_adapter）处理；与后端 `_capability` 同口径。 */
export function presetBalanceSupport(preset: PresetBalanceHost): PresetBalanceSupport {
  const balance = preset && typeof preset === "object" ? preset.balance : null;
  if (!balance || typeof balance !== "object") return { support: "unsupported", reason: "no_adapter" };
  if (balance.status === "supported") {
    return { support: balance.experimental === true ? "experimental" : "supported", reason: null };
  }
  if (balance.status === "unsupported") {
    const reason = typeof balance.reason === "string" && balance.reason.trim() ? balance.reason.trim() : "no_adapter";
    return { support: "unsupported", reason };
  }
  return { support: "unsupported", reason: "no_adapter" };
}

export function canReadProviderBalance(can: ((action: string) => boolean) | null | undefined): boolean {
  return typeof can === "function" && can(PROVIDER_BALANCE_ACTION) === true;
}

export function summaryPanelShouldRender(can: ((action: string) => boolean) | null | undefined): boolean {
  return canReadProviderBalance(can);
}

// ── 最新摘要、关注项与概览汇总 ────────────────────────────────────────────

export type ProviderBalanceSummaryKind = "never" | "ok" | "error" | "unsupported";
export type ProviderBalanceSummaryTone = "neutral" | "ok" | "warn" | "bad" | "muted";

export const SUMMARY_STATUS_TEXT: Record<ProviderBalanceSummaryKind, string> = {
  never: "未查询",
  ok: "已查询",
  error: "查询失败",
  unsupported: "不支持",
};

export const BALANCE_TONE_TEXT: Record<ProviderBalanceSummaryTone, string> = {
  neutral: "text-muted-foreground",
  ok: "text-ok",
  warn: "text-warn",
  bad: "text-destructive",
  muted: "text-faint",
};

export const BALANCE_TONE_DOT: Record<ProviderBalanceSummaryTone, string> = {
  neutral: "bg-off",
  ok: "bg-ok",
  warn: "bg-warn",
  bad: "bg-destructive",
  muted: "bg-off",
};

export type ProviderBalanceAttentionReason = "error" | "zero_balance" | "quota_high";

export type ProviderBalanceAttention = {
  providerId: string;
  providerName: string;
  reason: ProviderBalanceAttentionReason;
  /** 0=最新查询失败，1=余额不足，2=额度已用 ≥ 80%；越小越严重。 */
  severity: 0 | 1 | 2;
  text: string;
  detail: string | null;
  fetchedAt: string | null;
};

export type ProviderBalanceSummary = {
  kind: ProviderBalanceSummaryKind;
  statusText: string;
  tone: ProviderBalanceSummaryTone;
  label: string;
  valueText: string;
  /** 一行完整文案，接入方卡片 / 摘要面板 / 批量结果共用。 */
  text: string;
  detail: string | null;
  providerId: string;
  providerName: string;
  support: string;
  fetchedAt: string | null;
  lastSuccessAt: string | null;
  balanceItems: ProviderBalanceItem[];
  quotaPools: ProviderQuotaPool[];
  highestPool: HighestUsedPool | null;
  empty: BalanceEmptyState;
  attentions: ProviderBalanceAttention[];
  attention: ProviderBalanceAttention | null;
};

const SEVERITY_BY_REASON: Record<ProviderBalanceAttentionReason, 0 | 1 | 2> = {
  error: 0,
  zero_balance: 1,
  quota_high: 2,
};

export function balanceItemPrimaryText(item: ProviderBalanceItem): string {
  if (!item || typeof item !== "object") return "—";
  if (item.unlimited === true) return "无限";
  if (item.available === false) return "不可用";
  const remaining = toFiniteNumber(item.remaining);
  if (remaining !== null) return formatAmount(remaining, item.currency);
  return "—";
}

function pickPrimaryItem(items: ProviderBalanceItem[]): ProviderBalanceItem | null {
  if (items.length === 0) return null;
  const usable = items.find(
    (item) => item.unlimited === true || item.available === false || toFiniteNumber(item.remaining) !== null,
  );
  return usable ?? items[0];
}

function zeroBalanceAttention(
  providerId: string,
  providerName: string,
  items: ProviderBalanceItem[],
  fetchedAt: string | null,
): ProviderBalanceAttention | null {
  const item = items.find((entry) => {
    if (entry.unlimited === true) return false;
    const remaining = toFiniteNumber(entry.remaining);
    return remaining !== null && remaining <= 0;
  });
  if (!item) return null;
  const remaining = toFiniteNumber(item.remaining) as number;
  const text = "余额不足：" + formatAmount(remaining, item.currency);
  return {
    providerId,
    providerName,
    reason: "zero_balance",
    severity: SEVERITY_BY_REASON.zero_balance,
    text,
    detail: null,
    fetchedAt,
  };
}

function quotaHighAttention(
  providerId: string,
  providerName: string,
  pools: ProviderQuotaPool[],
  fetchedAt: string | null,
): ProviderBalanceAttention | null {
  const highest = highestUsedPool(pools);
  if (!highest || highest.usedPercent === null || highest.usedPercent < 80) return null;
  return {
    providerId,
    providerName,
    reason: "quota_high",
    severity: SEVERITY_BY_REASON.quota_high,
    text: highest.text,
    detail: null,
    fetchedAt,
  };
}

function sortAttentions(items: ProviderBalanceAttention[]): ProviderBalanceAttention[] {
  return [...items].sort(
    (a, b) =>
      a.severity - b.severity ||
      a.providerId.localeCompare(b.providerId) ||
      SEVERITY_BY_REASON[a.reason] - SEVERITY_BY_REASON[b.reason],
  );
}

export function providerBalanceSummary(
  entryInput: Partial<ProviderBalanceLatestEntry> | null | undefined,
): ProviderBalanceSummary {
  const entry = entryInput && typeof entryInput === "object" ? entryInput : {};
  const providerId = typeof entry.provider_id === "string" ? entry.provider_id : "";
  const providerName =
    typeof entry.provider_name === "string" && entry.provider_name.trim() ? entry.provider_name : providerId;
  const support = typeof entry.support === "string" && entry.support ? entry.support : "unknown";
  const latest =
    entry.latest && typeof entry.latest === "object" ? (entry.latest as ProviderBalanceLatestSnapshot) : null;
  const lastSuccessAt =
    typeof entry.last_success_at === "string" && entry.last_success_at ? entry.last_success_at : null;
  const fetchedAt =
    latest && typeof latest.fetched_at === "string" && latest.fetched_at ? latest.fetched_at : null;
  const balanceItems = sortBalanceItems(balanceItemsOf(latest));
  const quotaPools = sortQuotaPools(quotaPoolsOf(latest));
  const highestPool = highestUsedPool(quotaPools);
  const empty = balanceEmptyState(latest);

  const base = {
    providerId,
    providerName,
    support,
    fetchedAt,
    lastSuccessAt,
    balanceItems,
    quotaPools,
    highestPool,
    empty,
  };

  if (support === "unsupported") {
    const reasonText = unsupportedReasonText(entry.unsupported_reason);
    return {
      ...base,
      kind: "unsupported",
      statusText: SUMMARY_STATUS_TEXT.unsupported,
      tone: "muted",
      label: "不支持余额查询",
      valueText: reasonText,
      text: "不支持余额查询：" + reasonText,
      detail: null,
      attentions: [],
      attention: null,
    };
  }

  if (!latest) {
    return {
      ...base,
      kind: "never",
      statusText: SUMMARY_STATUS_TEXT.never,
      tone: "neutral",
      label: "上游余额",
      valueText: "未查询",
      text: "上游余额：未查询",
      detail: null,
      attentions: [],
      attention: null,
    };
  }

  const rawStatus = typeof latest.status === "string" ? latest.status : "";
  let kind: "ok" | "error";
  if (rawStatus === "error") kind = "error";
  else if (rawStatus === "ok") kind = "ok";
  else if (balanceItems.length > 0 || quotaPools.length > 0) kind = "ok";
  else kind = "error";

  if (kind === "error") {
    const code = typeof latest.error_code === "string" && latest.error_code ? latest.error_code : null;
    const reasonText = errorText(code ?? "balance_error");
    const detail = lastSuccessAt ? "上次成功 " + formatTimestamp(lastSuccessAt) : null;
    const text = "最近查询失败：" + reasonText;
    const attention: ProviderBalanceAttention = {
      providerId,
      providerName,
      reason: "error",
      severity: SEVERITY_BY_REASON.error,
      text,
      detail,
      fetchedAt,
    };
    return {
      ...base,
      kind: "error",
      statusText: SUMMARY_STATUS_TEXT.error,
      tone: "bad",
      label: "最近查询失败",
      valueText: reasonText,
      text,
      detail,
      attentions: [attention],
      attention,
    };
  }

  const attentions: ProviderBalanceAttention[] = [];
  const zero = zeroBalanceAttention(providerId, providerName, balanceItems, fetchedAt);
  if (zero) attentions.push(zero);
  const quota = quotaHighAttention(providerId, providerName, quotaPools, fetchedAt);
  if (quota) attentions.push(quota);

  if (balanceItems.length > 0) {
    const primary = pickPrimaryItem(balanceItems) as ProviderBalanceItem;
    const baseValue = balanceItemPrimaryText(primary);
    const currencies = new Set(
      balanceItems.map((item) => (item.currency ?? "").trim().toUpperCase()).filter((code) => code !== ""),
    );
    const valueText =
      baseValue !== "—" && currencies.size > 1 ? baseValue + " 等 " + currencies.size + " 种" : baseValue;
    return {
      ...base,
      kind: "ok",
      statusText: SUMMARY_STATUS_TEXT.ok,
      tone: attentions.length > 0 ? "warn" : "ok",
      label: "上游余额",
      valueText,
      text: "上游余额：" + valueText,
      detail: null,
      attentions,
      attention: attentions[0] ?? null,
    };
  }

  if (highestPool) {
    const valueText = quotaPools.map((pool) => poolUsageText(pool)).join(" · ");
    const tone = highestPool.usedPercent !== null && highestPool.usedPercent >= 80 ? "warn" : "ok";
    return {
      ...base,
      kind: "ok",
      statusText: SUMMARY_STATUS_TEXT.ok,
      tone,
      label: "套餐额度",
      valueText,
      text: "套餐额度：" + valueText,
      detail: null,
      attentions,
      attention: attentions[0] ?? null,
    };
  }

  return {
    ...base,
    kind: "ok",
    statusText: SUMMARY_STATUS_TEXT.ok,
    tone: "muted",
    label: "上游余额",
    valueText: "没有余额数据",
    text: "上游余额：没有余额数据",
    detail: null,
    attentions: [],
    attention: null,
  };
}

export function providerBalanceAttentions(
  entryInput: Partial<ProviderBalanceLatestEntry> | null | undefined,
): ProviderBalanceAttention[] {
  return providerBalanceSummary(entryInput).attentions;
}

export function collectAttention(
  entries: ReadonlyArray<Partial<ProviderBalanceLatestEntry> | null | undefined> | null | undefined,
): ProviderBalanceAttention[] {
  const list = Array.isArray(entries) ? entries : [];
  const items: ProviderBalanceAttention[] = [];
  for (const entry of list) items.push(...providerBalanceAttentions(entry));
  return sortAttentions(items);
}

export type ProviderBalanceOverviewCounts = {
  total: number;
  /** 已查询：有最新快照（成功或失败）。 */
  queried: number;
  zeroBalance: number;
  quotaHigh: number;
  failed: number;
  unsupported: number;
  never: number;
};

export type ProviderBalanceOverview = {
  counts: ProviderBalanceOverviewCounts;
  attention: ProviderBalanceAttention[];
  attentionTotal: number;
  /** 没有任何接入方查询过（全部未查询或不支持）。 */
  noQueries: boolean;
  noAttention: boolean;
  empty: boolean;
};

export function overviewBalanceSummary(
  entriesInput: ReadonlyArray<Partial<ProviderBalanceLatestEntry> | null | undefined> | null | undefined,
): ProviderBalanceOverview {
  const entries = Array.isArray(entriesInput) ? entriesInput : [];
  const counts: ProviderBalanceOverviewCounts = {
    total: entries.length,
    queried: 0,
    zeroBalance: 0,
    quotaHigh: 0,
    failed: 0,
    unsupported: 0,
    never: 0,
  };
  for (const entry of entries) {
    const summary = providerBalanceSummary(entry);
    if (summary.kind === "error") {
      counts.queried += 1;
      counts.failed += 1;
      continue;
    }
    if (summary.kind === "unsupported") {
      counts.unsupported += 1;
      continue;
    }
    if (summary.kind === "never") {
      counts.never += 1;
      continue;
    }
    counts.queried += 1;
    if (summary.attentions.some((item) => item.reason === "zero_balance")) counts.zeroBalance += 1;
    if (summary.attentions.some((item) => item.reason === "quota_high")) counts.quotaHigh += 1;
  }
  const attention = collectAttention(entries);
  return {
    counts,
    attention,
    attentionTotal: attention.length,
    noQueries: counts.queried === 0,
    noAttention: attention.length === 0,
    empty: entries.length === 0,
  };
}

export function overviewCountsText(
  counts: Pick<ProviderBalanceOverviewCounts, "queried" | "zeroBalance" | "quotaHigh" | "failed">,
): string {
  return (
    "已查询 " +
    counts.queried +
    " · 余额不足 " +
    counts.zeroBalance +
    " · 额度 ≥80% " +
    counts.quotaHigh +
    " · 失败 " +
    counts.failed
  );
}

// ── 订阅绑定额度摘要 ──────────────────────────────────────────────────────

export type SubscriptionQuotaPoolSummary = {
  poolId: string;
  window: string;
  label: string;
  usedPercent: number | null;
  remainingPercent: number | null;
  resetAt: string | null;
  resetText: string | null;
  text: string;
};

export type SubscriptionQuotaProviderSummary = {
  providerId: string;
  providerName: string;
  kind: ProviderBalanceSummaryKind;
  statusText: string;
  tone: ProviderBalanceSummaryTone;
  pools: SubscriptionQuotaPoolSummary[];
  text: string;
  href: string;
};

export type SubscriptionQuotaSummary = {
  items: SubscriptionQuotaProviderSummary[];
  total: number;
  more: number;
  moreText: string;
  empty: boolean;
};

export function subscriptionQuotaSummary(
  boundProviderIds: ReadonlyArray<string | null | undefined> | null | undefined,
  entriesInput: ReadonlyArray<Partial<ProviderBalanceLatestEntry> | null | undefined> | null | undefined,
  max = 3,
): SubscriptionQuotaSummary {
  const rawIds = Array.isArray(boundProviderIds) ? boundProviderIds : [];
  const seen = new Set<string>();
  const ids: string[] = [];
  for (const raw of rawIds) {
    if (typeof raw !== "string") continue;
    const id = raw.trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    ids.push(id);
  }
  const byId = new Map<string, Partial<ProviderBalanceLatestEntry>>();
  for (const entry of Array.isArray(entriesInput) ? entriesInput : []) {
    if (entry && typeof entry === "object" && typeof entry.provider_id === "string" && entry.provider_id) {
      byId.set(entry.provider_id, entry);
    }
  }
  const all: SubscriptionQuotaProviderSummary[] = ids.map((id) => {
    const entry = byId.get(id) ?? { provider_id: id };
    const summary = providerBalanceSummary(entry);
    const providerName =
      typeof entry.provider_name === "string" && entry.provider_name.trim() ? entry.provider_name : id;
    let text: string;
    if (summary.kind === "unsupported") text = "不支持：" + unsupportedReasonText(entry.unsupported_reason);
    else if (summary.kind === "never") text = "未查询";
    else if (summary.kind === "error") text = "查询失败";
    else if (summary.quotaPools.length === 0) text = "无套餐额度";
    else text = summary.quotaPools.map((pool) => quotaPoolSummaryText(pool)).join("；");

    const pools: SubscriptionQuotaPoolSummary[] = summary.quotaPools.map((pool) => {
      const resetAt = typeof pool.reset_at === "string" && pool.reset_at ? pool.reset_at : null;
      return {
        poolId: typeof pool.id === "string" ? pool.id : "",
        window: poolWindowLabel(pool.window),
        label: poolWindowLabel(pool.window),
        usedPercent: poolUsedPercent(pool),
        remainingPercent: poolRemainingPercent(pool),
        resetAt,
        resetText: resetAt ? "重置 " + formatTimestamp(resetAt) : null,
        text: quotaPoolSummaryText(pool),
      };
    });

    return {
      providerId: id,
      providerName,
      kind: summary.kind,
      statusText: summary.statusText,
      tone: summary.tone,
      pools,
      text,
      href: "/providers/" + encodeURIComponent(id),
    };
  });
  const effectiveMax = Number.isFinite(max) ? Math.max(1, Math.floor(max)) : 3;
  const items = all.slice(0, effectiveMax);
  const more = Math.max(0, all.length - items.length);
  return {
    items,
    total: all.length,
    more,
    moreText: more > 0 ? "另 " + more + " 个" : "",
    empty: all.length === 0,
  };
}

// ── 批量结果 ──────────────────────────────────────────────────────────────

export function batchItemToLatestEntry(
  itemInput: Partial<ProviderBalanceBatchItem> | null | undefined,
): ProviderBalanceLatestEntry {
  const item = itemInput && typeof itemInput === "object" ? itemInput : {};
  const providerId = typeof item.provider_id === "string" ? item.provider_id : "";
  const providerName =
    typeof item.provider_name === "string" && item.provider_name.trim() ? item.provider_name : providerId;
  const status = typeof item.status === "string" ? item.status : "";
  if (status === "unsupported") {
    return {
      provider_id: providerId,
      provider_name: providerName,
      enabled: item.enabled,
      support: "unsupported",
      unsupported_reason: typeof item.reason === "string" ? item.reason : null,
      latest: null,
      last_success_at: null,
    };
  }
  if (status === "ok") {
    return {
      provider_id: providerId,
      provider_name: providerName,
      enabled: item.enabled,
      support: item.experimental === true ? "experimental" : "supported",
      unsupported_reason: null,
      latest: {
        status: "ok",
        fetched_at: typeof item.fetched_at === "string" ? item.fetched_at : null,
        error_code: null,
        balance: item.balance ?? { items: [] },
        quota: item.quota ?? { pools: [] },
      },
      last_success_at: typeof item.fetched_at === "string" ? item.fetched_at : null,
    };
  }
  return {
    provider_id: providerId,
    provider_name: providerName,
    enabled: item.enabled,
    support: "supported",
    unsupported_reason: null,
    latest: {
      status: "error",
      fetched_at: typeof item.fetched_at === "string" ? item.fetched_at : null,
      error_code: typeof item.error === "string" ? item.error : null,
      balance: { items: [] },
      quota: { pools: [] },
    },
    last_success_at: null,
  };
}

export function batchItemSummary(itemInput: Partial<ProviderBalanceBatchItem> | null | undefined): ProviderBalanceSummary {
  return providerBalanceSummary(batchItemToLatestEntry(itemInput));
}

export function computeBatchSummary(
  resultsInput: ReadonlyArray<Partial<ProviderBalanceBatchItem> | null | undefined> | null | undefined,
): ProviderBalanceBatchSummaryCounts {
  const results = Array.isArray(resultsInput) ? resultsInput : [];
  const summary: ProviderBalanceBatchSummaryCounts = { total: results.length, ok: 0, unsupported: 0, error: 0 };
  for (const item of results) {
    const status = item && typeof item === "object" ? item.status : undefined;
    if (status === "ok") summary.ok += 1;
    else if (status === "unsupported") summary.unsupported += 1;
    else summary.error += 1;
  }
  return summary;
}

export function batchSummaryOf(
  response: { results?: ReadonlyArray<Partial<ProviderBalanceBatchItem> | null | undefined> | null } | null | undefined,
): ProviderBalanceBatchSummaryCounts {
  return computeBatchSummary(response?.results);
}

export function batchSummaryText(summary: ProviderBalanceBatchSummaryCounts): string {
  return (
    "共 " +
    summary.total +
    " 项 · 成功 " +
    summary.ok +
    " · 不支持 " +
    summary.unsupported +
    " · 失败 " +
    summary.error
  );
}

// ── 历史与趋势 ────────────────────────────────────────────────────────────

export type HistoryRange = "7d" | "30d" | "90d";

export const HISTORY_RANGES: readonly HistoryRange[] = ["7d", "30d", "90d"];

export const DEFAULT_HISTORY_RANGE: HistoryRange = "30d";

export const HISTORY_RANGE_OPTIONS: ReadonlyArray<{ value: HistoryRange; label: string }> = [
  { value: "7d", label: "7 天" },
  { value: "30d", label: "30 天" },
  { value: "90d", label: "90 天" },
];

export function normalizeHistoryRange(range?: string | null): HistoryRange {
  return range === "7d" || range === "30d" || range === "90d" ? range : DEFAULT_HISTORY_RANGE;
}

export function historyRangeLabel(range?: string | null): string {
  const normalized = normalizeHistoryRange(range);
  if (normalized === "7d") return "近 7 天";
  if (normalized === "90d") return "近 90 天";
  return "近 30 天";
}

export function historyRangeParams(
  range?: string | null,
  limit?: number | null,
): { range: HistoryRange; limit: number } {
  const normalized = normalizeHistoryRange(range);
  const effectiveLimit =
    typeof limit === "number" && Number.isFinite(limit)
      ? Math.min(500, Math.max(1, Math.floor(limit)))
      : 200;
  return { range: normalized, limit: effectiveLimit };
}

export type NormalizedBalanceSeries = {
  currency: string;
  type: string;
  label: string;
  points: BalanceTrendPoint[];
};

export type NormalizedQuotaSeries = {
  pool_id: string;
  window: string;
  unit: string;
  label: string;
  points: QuotaTrendPoint[];
};

function sortPointsAscending<T extends { fetched_at: string }>(points: T[]): T[] {
  return points
    .map((point, index) => ({ point, index, time: Date.parse(point.fetched_at) }))
    .sort((a, b) => {
      const at = Number.isNaN(a.time) ? Number.POSITIVE_INFINITY : a.time;
      const bt = Number.isNaN(b.time) ? Number.POSITIVE_INFINITY : b.time;
      return at - bt || a.index - b.index;
    })
    .map(({ point }) => point);
}

export function normalizeBalanceSeries(
  history: { trend?: { balance_series?: ReadonlyArray<BalanceTrendSeries | null> | null } | null } | null | undefined,
): NormalizedBalanceSeries[] {
  const raw = history?.trend?.balance_series;
  if (!Array.isArray(raw)) return [];
  const series: Array<{ item: NormalizedBalanceSeries; index: number }> = [];
  raw.forEach((item, index) => {
    if (!item || typeof item !== "object") return;
    const currency = typeof item.currency === "string" ? item.currency.trim() : "";
    const type = typeof item.type === "string" ? item.type.trim() : "";
    const pointsRaw: BalanceTrendPoint[] = Array.isArray(item.points) ? item.points : [];
    const points = sortPointsAscending(
      pointsRaw
        .filter((point): point is BalanceTrendPoint => Boolean(point && typeof point === "object" && typeof point.fetched_at === "string" && point.fetched_at))
        .map((point) => ({
          fetched_at: point.fetched_at,
          remaining: point.remaining ?? null,
          total: point.total ?? null,
        })),
    );
    series.push({
      item: { currency, type, label: balanceSeriesLabel({ currency, type }), points },
      index,
    });
  });
  return series
    .sort((a, b) => {
      const rankDiff = currencyRank(a.item.currency) - currencyRank(b.item.currency);
      if (rankDiff !== 0) return rankDiff;
      const currencyDiff = a.item.currency.toUpperCase().localeCompare(b.item.currency.toUpperCase());
      if (currencyDiff !== 0) return currencyDiff;
      const typeDiff = a.item.type.localeCompare(b.item.type);
      if (typeDiff !== 0) return typeDiff;
      return a.index - b.index;
    })
    .map(({ item }) => item);
}

export function quotaSeriesLabel(series: Pick<QuotaTrendSeries, "window" | "pool_id">): string {
  const window = typeof series.window === "string" ? series.window.trim() : "";
  const poolId = typeof series.pool_id === "string" ? series.pool_id.trim() : "";
  if (window) return poolWindowLabel(window) + " 使用额度";
  if (poolId) return poolId;
  return "额度池使用额度";
}

export function balanceSeriesLabel(series: Pick<BalanceTrendSeries, "currency" | "type">): string {
  const currency = typeof series.currency === "string" ? series.currency.trim() : "";
  const type = typeof series.type === "string" ? series.type.trim() : "";
  return (currency ? currency + " · " : "") + balanceTypeLabel(type);
}

export function normalizeQuotaSeries(
  history: { trend?: { quota_series?: ReadonlyArray<QuotaTrendSeries | null> | null } | null } | null | undefined,
): NormalizedQuotaSeries[] {
  const raw = history?.trend?.quota_series;
  if (!Array.isArray(raw)) return [];
  const series: Array<{ item: NormalizedQuotaSeries; index: number }> = [];
  raw.forEach((entry, index) => {
    if (!entry || typeof entry !== "object") return;
    const poolId = typeof entry.pool_id === "string" ? entry.pool_id.trim() : "";
    const window = typeof entry.window === "string" ? entry.window.trim() : "";
    const unit = typeof entry.unit === "string" ? entry.unit.trim() : "";
    const pointsRaw: QuotaTrendPoint[] = Array.isArray(entry.points) ? entry.points : [];
    const points = sortPointsAscending(
      pointsRaw
        .filter((point): point is QuotaTrendPoint => Boolean(point && typeof point === "object" && typeof point.fetched_at === "string" && point.fetched_at))
        .map((point) => ({
          fetched_at: point.fetched_at,
          used: point.used ?? null,
          remaining: point.remaining ?? null,
          limit: point.limit ?? null,
        })),
    );
    series.push({
      item: { pool_id: poolId, window, unit, label: quotaSeriesLabel({ window, pool_id: poolId }), points },
      index,
    });
  });
  return series
    .sort((a, b) => {
      const rankDiff = windowRank(a.item.window) - windowRank(b.item.window);
      if (rankDiff !== 0) return rankDiff;
      const poolDiff = a.item.pool_id.localeCompare(b.item.pool_id);
      if (poolDiff !== 0) return poolDiff;
      return a.index - b.index;
    })
    .map(({ item }) => item);
}

export function historySnapshots(
  history: { snapshots?: ReadonlyArray<ProviderBalanceSnapshot | null> | null } | null | undefined,
): ProviderBalanceSnapshot[] {
  const raw = history?.snapshots;
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is ProviderBalanceSnapshot => Boolean(item && typeof item === "object"));
}

export type HistoryEmptyState = {
  empty: boolean;
  hasSnapshots: boolean;
  hasBalanceSeries: boolean;
  hasQuotaSeries: boolean;
};

export function historyEmptyState(
  history:
    | {
        snapshots?: ReadonlyArray<ProviderBalanceSnapshot | null> | null;
        trend?: {
          balance_series?: ReadonlyArray<BalanceTrendSeries | null> | null;
          quota_series?: ReadonlyArray<QuotaTrendSeries | null> | null;
        } | null;
      }
    | null
    | undefined,
): HistoryEmptyState {
  const hasSnapshots = historySnapshots(history).length > 0;
  const hasBalanceSeries = normalizeBalanceSeries(history).length > 0;
  const hasQuotaSeries = normalizeQuotaSeries(history).length > 0;
  return {
    empty: !hasSnapshots && !hasBalanceSeries && !hasQuotaSeries,
    hasSnapshots,
    hasBalanceSeries,
    hasQuotaSeries,
  };
}

export function historySnapshotBalanceText(snapshot: ProviderBalanceSnapshot | null | undefined): string {
  const items = sortBalanceItems(balanceItemsOf(snapshot));
  const values = items.map((item) => balanceItemPrimaryText(item)).filter((value) => value !== "—");
  return values.length > 0 ? values.join(" / ") : "—";
}

export function historySnapshotQuotaText(snapshot: ProviderBalanceSnapshot | null | undefined): string {
  const pools = sortQuotaPools(quotaPoolsOf(snapshot));
  return pools.length > 0 ? pools.map((pool) => poolUsageText(pool)).join(" / ") : "—";
}

// ── 接口封装 ──────────────────────────────────────────────────────────────

function dispatchUnauthorized(): void {
  if (typeof window !== "undefined") window.dispatchEvent(new Event("agw:unauthorized"));
}

function isObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function errorFromBody(status: number, body: unknown): ProviderBalanceFetch<never> {
  const obj = isObject(body) ? body : {};
  const code = typeof obj.error === "string" ? obj.error : undefined;
  return { kind: "error", status, code, detail: balanceErrorText(obj, status) };
}

function networkError(): ProviderBalanceFetch<never> {
  return { kind: "error", detail: "管理面不可达" };
}

async function readJsonBody(res: Response): Promise<unknown> {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

async function requestJson(
  url: string,
  init?: RequestInit,
): Promise<{ res: Response } | { error: ProviderBalanceFetch<never> }> {
  try {
    return { res: await fetch(url, init) };
  } catch {
    return { error: networkError() };
  }
}

export async function fetchProviderBalance(
  providerId: string,
  refresh = false,
): Promise<ProviderBalanceFetch<ProviderBalanceResult>> {
  const attempt = await requestJson(
    BASE + "/api/providers/" + encodeURIComponent(providerId) + "/balance",
    {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ refresh: refresh === true }),
    },
  );
  if ("error" in attempt) return attempt.error;
  const { res } = attempt;
  if (res.status === 401) {
    dispatchUnauthorized();
    return { kind: "error", status: 401, code: "unauthorized", detail: "会话已失效，请重新登录" };
  }
  const body = await readJsonBody(res);
  if (!res.ok) return errorFromBody(res.status, body);
  if (!isObject(body)) return { kind: "error", status: res.status, detail: "余额查询结果格式不对" };
  return { kind: "ok", data: body as ProviderBalanceResult };
}

export async function fetchProviderBalances(
  options: { providerIds?: string[]; refresh?: boolean } = {},
): Promise<ProviderBalanceFetch<ProviderBalanceBatchResponse>> {
  const payload: Record<string, unknown> = { refresh: options.refresh === true };
  if (Array.isArray(options.providerIds) && options.providerIds.length > 0) {
    payload.provider_ids = options.providerIds;
  }
  const attempt = await requestJson(BASE + "/api/providers/balances/query", {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if ("error" in attempt) return attempt.error;
  const { res } = attempt;
  if (res.status === 401) {
    dispatchUnauthorized();
    return { kind: "error", status: 401, code: "unauthorized", detail: "会话已失效，请重新登录" };
  }
  const body = await readJsonBody(res);
  if (!res.ok) return errorFromBody(res.status, body);
  if (!isObject(body)) return { kind: "error", status: res.status, detail: "批量查询结果格式不对" };
  if (body.ok === false) return errorFromBody(res.status, body);
  if (!Array.isArray(body.results)) {
    return { kind: "error", status: res.status, detail: "批量查询结果格式不对" };
  }
  const results = body.results.filter(
    (item): item is ProviderBalanceBatchItem => Boolean(item && typeof item === "object"),
  );
  return {
    kind: "ok",
    data: {
      ok: true,
      queried_at: typeof body.queried_at === "string" ? body.queried_at : "",
      summary: computeBatchSummary(results),
      results,
    },
  };
}

export async function fetchProviderBalanceHistory(
  providerId: string,
  range: string = DEFAULT_HISTORY_RANGE,
  limit = 200,
): Promise<ProviderBalanceFetch<ProviderBalanceHistory>> {
  const params = historyRangeParams(range, limit);
  const url =
    BASE +
    "/api/providers/" +
    encodeURIComponent(providerId) +
    "/balance/history?range=" +
    encodeURIComponent(params.range) +
    "&limit=" +
    params.limit;
  const attempt = await requestJson(url, { headers: { Accept: "application/json" } });
  if ("error" in attempt) return attempt.error;
  const { res } = attempt;
  if (res.status === 401) {
    dispatchUnauthorized();
    return { kind: "error", status: 401, code: "unauthorized", detail: "会话已失效，请重新登录" };
  }
  const body = await readJsonBody(res);
  if (!res.ok) return errorFromBody(res.status, body);
  if (!isObject(body)) return { kind: "error", status: res.status, detail: "历史趋势结果格式不对" };
  if (body.ok === false) return errorFromBody(res.status, body);
  return { kind: "ok", data: body as ProviderBalanceHistory };
}

export async function fetchProviderBalanceLatest(
  providerIds?: string[],
): Promise<ProviderBalanceFetch<ProviderBalanceLatestResponse>> {
  const ids = Array.isArray(providerIds)
    ? providerIds.filter((id): id is string => typeof id === "string" && id.trim() !== "")
    : [];
  const query = ids.length > 0 ? "?provider_ids=" + ids.map((id) => encodeURIComponent(id)).join(",") : "";
  const attempt = await requestJson(BASE + "/api/providers/balances/latest" + query, {
    headers: { Accept: "application/json" },
  });
  if ("error" in attempt) return attempt.error;
  const { res } = attempt;
  if (res.status === 401) {
    dispatchUnauthorized();
    return { kind: "error", status: 401, code: "unauthorized", detail: "会话已失效，请重新登录" };
  }
  const body = await readJsonBody(res);
  if (!res.ok) return errorFromBody(res.status, body);
  if (!isObject(body)) return { kind: "error", status: res.status, detail: "最新摘要结果格式不对" };
  if (body.ok === false) return errorFromBody(res.status, body);
  const providers = Array.isArray(body.providers)
    ? body.providers.filter(
        (item): item is ProviderBalanceLatestEntry => Boolean(item && typeof item === "object"),
      )
    : [];
  return {
    kind: "ok",
    data: {
      sampled_at: typeof body.sampled_at === "string" ? body.sampled_at : undefined,
      providers,
    },
  };
}


const autoRefreshInFlight = new Map<string, Promise<ProviderBalanceFetch<ProviderBalanceBatchResponse>>>();

async function autoRefreshProviderIds(ids: string[]): Promise<boolean> {
  let ok = true;
  for (const chunk of chunkProviderIds(ids)) {
    const key = chunk.join(",");
    let pending = autoRefreshInFlight.get(key);
    if (!pending) {
      pending = fetchProviderBalances({ providerIds: chunk, refresh: false }).finally(() => {
        autoRefreshInFlight.delete(key);
      });
      autoRefreshInFlight.set(key, pending);
    }
    const result = await pending;
    if (result.kind === "error") {
      ok = false;
      if (result.status === 401) break;
    }
  }
  return ok;
}

/**
 * 读取最新摘要，并在存在缺失 / 超过 5 分钟的支持类接入方时自动调用批量查询（refresh=false）后重读摘要。
 * 最新摘要读取失败按原错误返回；自动刷新失败不覆盖已有展示，按已有摘要返回。
 */
export async function fetchProviderBalanceLatestWithAutoRefresh(
  providerIds?: string[],
  options: ProviderBalanceLatestAutoOptions = {},
): Promise<ProviderBalanceFetch<ProviderBalanceLatestResponse>> {
  const first = await fetchProviderBalanceLatest(providerIds);
  if (first.kind !== "ok") return first;
  options.onUpdate?.(first.data);
  const staleIds = staleBalanceProviderIds(first.data.providers, options.now ?? Date.now(), options.staleMs);
  if (staleIds.length === 0) return first;
  options.onRefreshingChange?.(true);
  try {
    const refreshed = await autoRefreshProviderIds(staleIds);
    if (!refreshed) return first;
    const second = await fetchProviderBalanceLatest(providerIds);
    if (second.kind === "error") return first;
    options.onUpdate?.(second.data);
    return second;
  } finally {
    options.onRefreshingChange?.(false);
  }
}
