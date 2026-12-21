/** 账期与成本重算页的纯展示规则（不依赖 React，供页面与纯函数测试共用）。 */

export const RECOMPUTE_REASON_TEXT: Record<string, string> = {
  missing_price: "缺少价格",
  missing_tokens: "缺少令牌数",
  invalid_time: "事件时间无效",
};

function utcStampText(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

export const DIFF_BASELINE_TEXT: Record<string, string> = {
  none: "首次重算（无上一版本）",
  previous: "对比上一版本",
};

/** 统计时区偏移（分钟）→ UTC±HH:MM。 */
export function timezoneOffsetLabel(minutes: number): string {
  const value = Number.isFinite(minutes) ? Math.trunc(minutes) : 0;
  const sign = value < 0 ? "-" : "+";
  const abs = Math.abs(value);
  const hours = Math.floor(abs / 60);
  const mins = abs % 60;
  return "UTC" + sign + String(hours).padStart(2, "0") + ":" + String(mins).padStart(2, "0");
}

/** 自然月 UTC 边界展示：左闭右开。 */
export function periodBoundsText(start?: string | null, end?: string | null): string {
  if (!start || !end) return "—";
  return utcStampText(start) + " → " + utcStampText(end) + "（左闭右开）";
}

export type CurrencyAmountView = {
  currency: string;
  amount_micros: number;
  calls: number;
  tokens_in: number;
  tokens_out: number;
};

/** 合计按币种分行（不跨币种相加），币种按字母序。 */
export function currencyAmounts(totals?: { by_currency?: Record<string, Partial<CurrencyAmountView>> } | null): CurrencyAmountView[] {
  const byCurrency = totals?.by_currency;
  if (!byCurrency) return [];
  return Object.keys(byCurrency)
    .sort()
    .map((currency) => {
      const item = byCurrency[currency] ?? {};
      return {
        currency,
        amount_micros: Number(item.amount_micros ?? 0),
        calls: Number(item.calls ?? 0),
        tokens_in: Number(item.tokens_in ?? 0),
        tokens_out: Number(item.tokens_out ?? 0),
      };
    });
}

/** 未计价占比：0.0566 → "5.7%"；无数据返回 "—"。 */
export function unpricedRatioText(ratio?: number | null): string {
  if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return "—";
  return (ratio * 100).toFixed(1) + "%";
}

/** 未计价原因汇总成一行。 */
export function unpricedReasonText(byReason?: Record<string, number> | null): string {
  if (!byReason) return "";
  return Object.keys(byReason)
    .filter((key) => Number(byReason[key]) > 0)
    .map((key) => (RECOMPUTE_REASON_TEXT[key] ?? key) + " " + Number(byReason[key]) + " 次")
    .join("；");
}

export type CurrencyDeltaView = {
  currency: string;
  amount_delta_micros: number;
  calls_delta: number;
  tokens_delta: number;
};

/** 差异汇总按币种列出，币种按字母序。 */
export function currencyDeltas(diff?: { by_currency?: Record<string, Partial<CurrencyDeltaView>> } | null): CurrencyDeltaView[] {
  const byCurrency = diff?.by_currency;
  if (!byCurrency) return [];
  return Object.keys(byCurrency)
    .sort()
    .map((currency) => {
      const item = byCurrency[currency] ?? {};
      return {
        currency,
        amount_delta_micros: Number(item.amount_delta_micros ?? 0),
        calls_delta: Number(item.calls_delta ?? 0),
        tokens_delta: Number(item.tokens_delta ?? 0),
      };
    });
}

/** 差异行变化摘要：新增 / 消失 / 变更行数。 */
export function diffCountsText(diff?: { added_lines?: number; removed_lines?: number; changed_lines?: number } | null): string {
  if (!diff) return "—";
  const added = Number(diff.added_lines ?? 0);
  const removed = Number(diff.removed_lines ?? 0);
  const changed = Number(diff.changed_lines ?? 0);
  return "新增 " + added + " 行 · 消失 " + removed + " 行 · 变更 " + changed + " 行";
}
