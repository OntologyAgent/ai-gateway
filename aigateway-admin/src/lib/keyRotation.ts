/** 密钥轮换余量（宽限期）共享纯函数：页面轮换表单与对话轮换 ops 共用同一套选项、校验与截止计算。 */

export const MAX_GRACE_HOURS = 8760;
export const DEFAULT_GRACE_HOURS = 72;

export const GRACE_PRESETS = [
  { value: "1h", label: "1 小时", hours: 1 },
  { value: "1d", label: "1 天", hours: 24 },
  { value: "3d", label: "3 天", hours: 72 },
  { value: "7d", label: "7 天", hours: 168 },
] as const;

export type GracePreset = (typeof GRACE_PRESETS)[number];

export type GraceHoursParse =
  | { ok: true; hours: number; error: null }
  | { ok: false; hours: null; error: string };

/** 宽限期小时数：大于 0 且不超过 8760，允许小数；空值、非数字、越界都给出中文原因。 */
export function parseGraceHours(raw: unknown): GraceHoursParse {
  if (raw === null || raw === undefined) {
    return { ok: false, hours: null, error: "宽限期要填 0 到 8760 之间的小时数" };
  }
  const text = typeof raw === "string" ? raw.trim() : String(raw).trim();
  if (!text) {
    return { ok: false, hours: null, error: "宽限期要填 0 到 8760 之间的小时数" };
  }
  const hours = Number(text);
  if (!Number.isFinite(hours)) {
    return { ok: false, hours: null, error: "宽限期要是数字" };
  }
  if (hours <= 0 || hours > MAX_GRACE_HOURS) {
    return { ok: false, hours: null, error: "宽限期要大于 0 且不超过 8760 小时" };
  }
  return { ok: true, hours, error: null };
}

/** 小时 → 毫秒：统一用 Math.round(小时 × 3,600,000)。 */
export function graceMsFromHours(hours: number): number {
  return Math.round(hours * 3_600_000);
}

export type GraceDeadlineInput = {
  oldExpiresAt?: string | null;
  graceHours: number;
  nowMs?: number;
};

export type GraceDeadlineResult =
  | { ok: true; graceMs: number; until: string; oldExpiresEarlier: boolean; error: null }
  | { ok: false; graceMs: number; until: null; oldExpiresEarlier: false; error: string };

/** 把毫秒时刻向下取整到 UTC 秒并写成 YYYY-MM-DDTHH:MM:SSZ。 */
function utcSeconds(ms: number): string {
  return new Date(Math.floor(ms / 1000) * 1000).toISOString().slice(0, 19) + "Z";
}

/** 旧密钥宽限截止 = min(原到期（有且可解析时）, 现在 + 宽限期)，UTC 秒取整；不延长早于宽限期的原到期。
 *  取整后不晚于当前整秒的视为截止已经过去，拒绝并说明原因。 */
export function computeGraceDeadline({
  oldExpiresAt,
  graceHours,
  nowMs = Date.now(),
}: GraceDeadlineInput): GraceDeadlineResult {
  const graceMs = graceMsFromHours(graceHours);
  const graceEndMs = nowMs + graceMs;
  const oldText = oldExpiresAt === null || oldExpiresAt === undefined ? "" : String(oldExpiresAt).trim();
  let oldMs: number | null = null;
  if (oldText) {
    oldMs = Date.parse(oldText);
    if (!Number.isFinite(oldMs)) {
      return {
        ok: false,
        graceMs,
        until: null,
        oldExpiresEarlier: false,
        error: "旧密钥到期时间读不出来，不能轮换",
      };
    }
  }
  const oldExpiresEarlier = oldMs !== null && oldMs < graceEndMs;
  const effectiveMs = oldMs !== null ? Math.min(graceEndMs, oldMs) : graceEndMs;
  const currentSecondMs = Math.floor(nowMs / 1000) * 1000;
  if (Math.floor(effectiveMs / 1000) * 1000 <= currentSecondMs) {
    return {
      ok: false,
      graceMs,
      until: null,
      oldExpiresEarlier: false,
      error: "宽限截止已经过去（旧密钥原到期更早或已过期），这把密钥不能轮换",
    };
  }
  return { ok: true, graceMs, until: utcSeconds(effectiveMs), oldExpiresEarlier, error: null };
}
