/** 日期时间选择器的纯函数：RFC3339 与本地 Date 互转、月历网格、展示文案。 */

const pad2 = (n: number) => String(n).padStart(2, "0");

export const WEEKDAY_LABELS = ["一", "二", "三", "四", "五", "六", "日"] as const;

/** 解析 RFC 3339 时间；空串或解析失败返回 null。 */
export function parseRfc3339(value: string | null | undefined): Date | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** 按本地时区把 Date 写成秒级 RFC 3339 的 UTC 写法（Z），与网关/管理面校验口径一致。 */
export function formatRfc3339Utc(date: Date): string {
  return date.toISOString().slice(0, 19) + "Z";
}

/** 本地时区的日期时间展示（YYYY-MM-DD HH:mm）。 */
export function formatLocalDateTime(date: Date): string {
  return (
    date.getFullYear() +
    "-" +
    pad2(date.getMonth() + 1) +
    "-" +
    pad2(date.getDate()) +
    " " +
    pad2(date.getHours()) +
    ":" +
    pad2(date.getMinutes())
  );
}

/** 解析本地日期 YYYY-MM-DD；非法日期（如 2026-02-31）返回 null。 */
export function parseYmd(value: string | null | undefined): Date | null {
  if (!value) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return null;
  const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return formatLocalDate(date) === value ? date : null;
}

/** 本地时区的日期（YYYY-MM-DD）。 */
export function formatLocalDate(date: Date): string {
  return date.getFullYear() + "-" + pad2(date.getMonth() + 1) + "-" + pad2(date.getDate());
}

/** 当前本地时区相对 UTC 的偏移标签，例如 UTC+08:00 / UTC。 */
export function formatTimeZoneLabel(date: Date): string {
  const offset = -date.getTimezoneOffset();
  if (offset === 0) return "UTC";
  const sign = offset > 0 ? "+" : "-";
  const abs = Math.abs(offset);
  return "UTC" + sign + pad2(Math.floor(abs / 60)) + ":" + pad2(abs % 60);
}

export function monthKey(year: number, monthIndex: number): string {
  return year + "-" + pad2(monthIndex + 1);
}

export function monthLabel(year: number, monthIndex: number): string {
  return year + "年" + (monthIndex + 1) + "月";
}

/** 前后翻月（monthIndex 0-11），跨年自动进位。 */
export function addMonths(year: number, monthIndex: number, delta: number): { year: number; month: number } {
  const next = new Date(year, monthIndex + delta, 1);
  return { year: next.getFullYear(), month: next.getMonth() };
}

/** 以周一开头的 6 周月历网格（42 天），用于日历选择面板。 */
export function buildMonthGrid(year: number, monthIndex: number): { date: Date; inMonth: boolean }[] {
  const first = new Date(year, monthIndex, 1);
  const offset = (first.getDay() + 6) % 7;
  const start = new Date(year, monthIndex, 1 - offset);
  return Array.from({ length: 42 }, (_, index) => {
    const date = new Date(start.getFullYear(), start.getMonth(), start.getDate() + index);
    return { date, inMonth: date.getMonth() === monthIndex };
  });
}

/** 组合本地日期与时分（秒固定 0）。 */
export function combineLocalDateTime(day: Date, hours: number, minutes: number): Date {
  return new Date(day.getFullYear(), day.getMonth(), day.getDate(), hours, minutes, 0, 0);
}
