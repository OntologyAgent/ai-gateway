/** 把 UTC 的 ISO 时间戳（2026-12-15T08:00:00Z）显示成「2026-12-15 08:00:00 UTC」；不转本地时区。 */
export function utcStamp(value: string): string {
  return value.replace("T", " ").replace("Z", " UTC");
}

/** 同 utcStamp，但空值显示「—」；列表与详情里的时间列统一用它。 */
export function utcStampOrDash(value: string | null | undefined): string {
  return value ? utcStamp(value) : "—";
}
