/** 微单位金额（1e-6 原币）展示的统一口径：币种符号只区分 CNY 与其它。 */

export function currencySymbol(currency: string | null | undefined): string {
  return currency === "CNY" ? "¥" : "$";
}

/** 微单位 → 带币种符号的数值文本；最多保留 maxFractionDigits 位小数。 */
export function formatMicrosAmount(
  micros: number,
  currency: string | null | undefined,
  maxFractionDigits = 6,
): string {
  return currencySymbol(currency) + (micros / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: maxFractionDigits });
}
