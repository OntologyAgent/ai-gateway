/** 配额表单的纯函数：金额 / 计数的解析、回填与变更操作组装。单位与网关一致。 */

import type { QuotaPolicyRow } from "@/lib/v12";

export type QuotaDraft = {
  period: string;
  maxRequests: string;
  maxTokens: string;
  maxAmount: string;
  rpm: string;
  tpm: string;
  concurrency: string;
  limitMode: string;
  overageAction: string;
  reason: string;
};

export type QuotaField =
  | "maxRequests"
  | "maxTokens"
  | "maxAmount"
  | "rpm"
  | "tpm"
  | "concurrency"
  | "reason";

const COUNT_LIMITS: Record<string, { label: string; max: number }> = {
  maxRequests: { label: "请求上限", max: Number.MAX_SAFE_INTEGER },
  maxTokens: { label: "令牌上限", max: Number.MAX_SAFE_INTEGER },
  rpm: { label: "每分钟请求数", max: Number.MAX_SAFE_INTEGER },
  tpm: { label: "每分钟令牌数", max: Number.MAX_SAFE_INTEGER },
  concurrency: { label: "并发上限", max: Number.MAX_SAFE_INTEGER },
};

export function emptyQuotaDraft(): QuotaDraft {
  return {
    period: "month",
    maxRequests: "",
    maxTokens: "",
    maxAmount: "",
    rpm: "",
    tpm: "",
    concurrency: "",
    limitMode: "soft",
    overageAction: "alert",
    reason: "",
  };
}

/** 微单位金额 → 表单里的美元文本；-1 / 0 / 空保留语义。 */
export function quotaAmountInput(micros: number | null | undefined): string {
  if (micros === null || micros === undefined) return "";
  if (micros === -1 || micros === 0) return String(micros);
  const whole = Math.floor(micros / 1_000_000);
  const frac = String(micros % 1_000_000).padStart(6, "0").replace(/0+$/, "");
  return frac ? `${whole}.${frac}` : String(whole);
}

export function quotaPolicyToDraft(
  policy: QuotaPolicyRow | null,
  _scopeKind: string,
  _scopeId: string,
): QuotaDraft {
  if (!policy) {
    const base = emptyQuotaDraft();
    return base;
  }
  return {
    period: policy.period || "month",
    maxRequests: policy.max_requests === null ? "" : String(policy.max_requests),
    maxTokens: policy.max_tokens === null ? "" : String(policy.max_tokens),
    maxAmount: quotaAmountInput(policy.max_amount_micros),
    rpm: policy.rpm === null ? "" : String(policy.rpm),
    tpm: policy.tpm === null ? "" : String(policy.tpm),
    concurrency: policy.concurrency === null ? "" : String(policy.concurrency),
    limitMode: policy.limit_mode || "soft",
    overageAction: policy.overage_action || "alert",
    reason: policy.reason ?? "",
  };
}

function parseCount(
  field: string,
  raw: string,
): { ok: true; value: number | null } | { ok: false; error: string } {
  const text = raw.trim();
  const meta = COUNT_LIMITS[field];
  if (!text) return { ok: true, value: null };
  if (!/^-?\d+$/.test(text)) {
    return { ok: false, error: `${meta.label}要填整数（留空继承 / 0 禁止 / -1 不限）` };
  }
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value < -1 || value > meta.max) {
    return { ok: false, error: `${meta.label}只能是 -1（不限）、0（禁止）或正整数` };
  }
  return { ok: true, value };
}

function parseAmount(raw: string): { ok: true; value: number | null } | { ok: false; error: string } {
  const text = raw.trim();
  if (!text) return { ok: true, value: null };
  if (text === "-1" || text === "0") return { ok: true, value: Number(text) };
  if (text.startsWith("-")) {
    return { ok: false, error: "金额上限只能是 -1（不限）、0（禁止）或正数（美元，最多 6 位小数）" };
  }
  const matched = /^(\d+)(?:\.(\d{1,6}))?$/.exec(text);
  if (!matched) {
    return { ok: false, error: "金额上限要是美元数字，最多 6 位小数（留空继承 / 0 禁止 / -1 不限）" };
  }
  const whole = Number(matched[1]);
  const frac = Number((matched[2] ?? "").padEnd(6, "0"));
  const value = whole * 1_000_000 + frac;
  if (!Number.isSafeInteger(value) || value <= 0) {
    return { ok: false, error: "金额上限超出可表示范围" };
  }
  return { ok: true, value };
}

export function buildQuotaUpsertOp(
  scopeKind: string,
  scopeId: string,
  draft: QuotaDraft,
): { ok: true; op: Record<string, unknown> } | { ok: false; errors: Partial<Record<QuotaField, string>> } {
  const errors: Partial<Record<QuotaField, string>> = {};
  const op: Record<string, unknown> = {
    op: "quota.upsert",
    scope_kind: scopeKind,
    scope_id: scopeId,
    period: draft.period,
    limit_mode: draft.limitMode,
    overage_action: draft.overageAction,
  };
  const numbers: Array<[keyof QuotaDraft, string, QuotaField]> = [
    ["maxRequests", "max_requests", "maxRequests"],
    ["maxTokens", "max_tokens", "maxTokens"],
    ["rpm", "rpm", "rpm"],
    ["tpm", "tpm", "tpm"],
    ["concurrency", "concurrency", "concurrency"],
  ];
  for (const [field, opKey, errorKey] of numbers) {
    const parsed = parseCount(field, draft[field]);
    if (!parsed.ok) errors[errorKey] = parsed.error;
    else if (parsed.value !== null) op[opKey] = parsed.value;
  }
  const amount = parseAmount(draft.maxAmount);
  if (!amount.ok) errors.maxAmount = amount.error;
  else if (amount.value !== null) op.max_amount_micros = amount.value;
  const reason = draft.reason.trim();
  if (Array.from(reason).length > 256) errors.reason = "理由最长 256 个字";
  else if ([...reason].some((char) => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127)) {
    errors.reason = "理由里不能有控制字符";
  } else if (reason) {
    op.reason = reason;
  }
  if (Object.keys(errors).length > 0) return { ok: false, errors };
  return { ok: true, op };
}
