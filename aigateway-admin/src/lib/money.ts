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

/** 单价微单位上限（1e9 = 1000 原币 / 百万 token），与后端定价校验一致。 */
export const MAX_PRICE_MICROS = 1_000_000_000;

/** 微单位（1e-6 原币 / 百万 token）→ 表单里给人看的原币单价文本（去尾零，最多 6 位小数）。 */
export function microsToPriceInput(micros: number | null | undefined): string {
  if (micros === null || micros === undefined) return "";
  const value = Math.round(micros);
  const whole = Math.floor(Math.abs(value) / 1_000_000);
  const frac = String(Math.abs(value) % 1_000_000).padStart(6, "0").replace(/0+$/, "");
  return (value < 0 ? "-" : "") + (frac ? whole + "." + frac : String(whole));
}

export type PriceInputParse =
  | { ok: true; value: number }
  | { ok: false; reason: "empty" | "format" | "precision" | "range" };

/** 原币 / 百万 token 文本 → 微单位（1e-6 原币）；最多 6 位小数，范围 0–MAX_PRICE_MICROS。 */
export function priceInputToMicros(raw: string): PriceInputParse {
  const text = raw.trim();
  if (!text) return { ok: false, reason: "empty" };
  if (!/^\d+(\.\d+)?$/.test(text)) return { ok: false, reason: "format" };
  const [wholeText, fracText = ""] = text.split(".");
  if (fracText.length > 6) return { ok: false, reason: "precision" };
  const whole = Number(wholeText);
  if (!Number.isSafeInteger(whole)) return { ok: false, reason: "range" };
  const value = whole * 1_000_000 + Number(fracText.padEnd(6, "0"));
  if (!Number.isSafeInteger(value) || value > MAX_PRICE_MICROS) return { ok: false, reason: "range" };
  return { ok: true, value };
}
