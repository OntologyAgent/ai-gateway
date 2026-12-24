//! 统计时区（第一期）：固定 UTC 偏移的唯一解析与「按偏移取统计日」实现。
//!
//! 边界：事件时间戳始终是 UTC；这里只做「配置字符串 ↔ 偏移分钟」与「UTC 时间戳 → 统计日」，
//! 不读时钟、不碰数据库。登记库 settings 读取也收在这里，三条命令与网关共用同一份解析口径。

use sqlx::SqlitePool;

/// 登记库 settings 表里的配置键（唯一键名）。
pub const DAY_OFFSET_KEY: &str = "usage.day_offset";

/// 把配置值解析成 UTC 偏移分钟数。
///
/// 接受 `UTC`（或 `Z`）、`+08:00` / `-05:30`，也容忍 `UTC+08:00` 写法。
/// 范围 -12:00 ～ +14:00；分钟必须 00–59。空值、乱写、越界都返回 None。
pub fn parse_offset_minutes(raw: &str) -> Option<i32> {
    let text = raw.trim();
    if text.is_empty() {
        return None;
    }
    if text.eq_ignore_ascii_case("utc") || text.eq_ignore_ascii_case("z") {
        return Some(0);
    }
    let rest = if text.len() > 3
        && text
            .get(..3)
            .is_some_and(|prefix| prefix.eq_ignore_ascii_case("utc"))
    {
        &text[3..]
    } else {
        text
    };
    let bytes = rest.as_bytes();
    if bytes.len() != 6 || (bytes[0] != b'+' && bytes[0] != b'-') || bytes[3] != b':' {
        return None;
    }
    let hours: i32 = rest.get(1..3)?.parse().ok()?;
    let minutes: i32 = rest.get(4..6)?.parse().ok()?;
    if minutes >= 60 {
        return None;
    }
    let total = hours * 60 + minutes;
    let signed = if bytes[0] == b'-' { -total } else { total };
    if !(-720..=840).contains(&signed) {
        return None;
    }
    Some(signed)
}

/// 规范化的配置写法：0 → `UTC`，其余 → `+HH:MM` / `-HH:MM`。
pub fn normalize_offset(minutes: i32) -> Option<String> {
    if !(-720..=840).contains(&minutes) {
        return None;
    }
    if minutes == 0 {
        return Some("UTC".into());
    }
    let sign = if minutes < 0 { '-' } else { '+' };
    let abs = minutes.abs();
    Some(format!("{sign}{:02}:{:02}", abs / 60, abs % 60))
}

/// 给人看 / 接口返回的标签：`UTC` 或 `UTC+08:00`。
pub fn offset_label(minutes: i32) -> String {
    match normalize_offset(minutes) {
        Some(text) if text == "UTC" => "UTC".into(),
        Some(text) => format!("UTC{text}"),
        None => "UTC".into(),
    }
}

fn leap(year: i32) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i32, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if leap(year) => 29,
        2 => 28,
        _ => 30,
    }
}

/// 在 UTC 日期上加减天数（偏移最多 ±14 小时，天数变化只可能是 -1 / 0 / +1，仍按通用写法处理）。
fn shift_date(mut year: i32, mut month: u32, mut day: u32, delta: i32) -> (i32, u32, u32) {
    if delta >= 0 {
        for _ in 0..delta {
            day += 1;
            if day > days_in_month(year, month) {
                day = 1;
                month += 1;
                if month > 12 {
                    month = 1;
                    year += 1;
                }
            }
        }
    } else {
        for _ in 0..(-delta) {
            if day > 1 {
                day -= 1;
            } else {
                month -= 1;
                if month == 0 {
                    month = 12;
                    year -= 1;
                }
                day = days_in_month(year, month);
            }
        }
    }
    (year, month, day)
}

/// 把 UTC 事件时间戳按偏移换算成统计日 `YYYY-MM-DD`。
///
/// 时间戳形状形如 `2026-12-14T16:00:00Z`；读不出日期时退回前 10 个字符，保证旁路写入不因脏数据整条失败。
pub fn reporting_day(ts: &str, offset_minutes: i32) -> String {
    let fallback = || ts.get(0..10).unwrap_or(ts).to_string();
    if ts.len() < 19 {
        return fallback();
    }
    let year: i32 = match ts[0..4].parse() {
        Ok(v) => v,
        Err(_) => return fallback(),
    };
    let month: u32 = match ts[5..7].parse() {
        Ok(v) if (1..=12).contains(&v) => v,
        _ => return fallback(),
    };
    let day: u32 = match ts[8..10].parse() {
        Ok(v) if (1..=days_in_month(year, month)).contains(&v) => v,
        _ => return fallback(),
    };
    let hour: i32 = match ts[11..13].parse() {
        Ok(v) if (0..=23).contains(&v) => v,
        _ => return fallback(),
    };
    let minute: i32 = match ts[14..16].parse() {
        Ok(v) if (0..=59).contains(&v) => v,
        _ => return fallback(),
    };
    if ts.as_bytes()[4] != b'-' || ts.as_bytes()[7] != b'-' || ts.as_bytes()[10] != b'T' {
        return fallback();
    }
    let total = hour * 60 + minute + offset_minutes;
    let day_delta = total.div_euclid(1440);
    let (y, m, d) = shift_date(year, month, day, day_delta);
    format!("{y:04}-{m:02}-{d:02}")
}

/// 从登记库读统计时区偏移；表或键不存在、值不合法一律按 UTC（0）处理。
pub async fn read_day_offset(pool: &SqlitePool) -> i32 {
    let row = sqlx::query("SELECT value FROM settings WHERE key = ?1")
        .bind(DAY_OFFSET_KEY)
        .fetch_optional(pool)
        .await;
    match row {
        Ok(Some(row)) => {
            use sqlx::Row;
            let value: Option<String> = row.try_get("value").ok();
            value.as_deref().and_then(parse_offset_minutes).unwrap_or(0)
        }
        _ => 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_and_normalizes_offsets() {
        assert_eq!(parse_offset_minutes("UTC"), Some(0));
        assert_eq!(parse_offset_minutes("utc"), Some(0));
        assert_eq!(parse_offset_minutes("+08:00"), Some(480));
        assert_eq!(parse_offset_minutes("-05:30"), Some(-330));
        assert_eq!(parse_offset_minutes("UTC+08:00"), Some(480));
        assert_eq!(parse_offset_minutes("+14:00"), Some(840));
        assert_eq!(parse_offset_minutes("-12:00"), Some(-720));
        assert_eq!(parse_offset_minutes("+14:01"), None);
        assert_eq!(parse_offset_minutes("-12:01"), None);
        assert_eq!(parse_offset_minutes("+08:60"), None);
        assert_eq!(parse_offset_minutes("Asia/Shanghai"), None);
        assert_eq!(
            parse_offset_minutes("a中"),
            None,
            "非 ASCII 前缀不能按字节切崩"
        );
        assert_eq!(parse_offset_minutes("＋08:00"), None);
        assert_eq!(parse_offset_minutes("UTC中"), None);
        assert_eq!(normalize_offset(480).as_deref(), Some("+08:00"));
        assert_eq!(normalize_offset(0).as_deref(), Some("UTC"));
        assert_eq!(offset_label(480), "UTC+08:00");
        assert_eq!(offset_label(0), "UTC");
        assert_eq!(offset_label(-330), "UTC-05:30");
    }

    #[test]
    fn reporting_day_crosses_utc_day_boundaries() {
        // UTC 16:00 → +08 次日 00:00
        assert_eq!(reporting_day("2026-12-14T16:00:00Z", 480), "2026-12-15");
        assert_eq!(reporting_day("2026-12-14T15:59:59Z", 480), "2026-12-14");
        // 负偏移跨回前一天
        assert_eq!(reporting_day("2026-12-15T02:00:00Z", -300), "2026-12-14");
        assert_eq!(reporting_day("2026-12-15T05:00:00Z", -300), "2026-12-15");
        // 跨月、跨年、闰年
        assert_eq!(reporting_day("2026-12-31T20:00:00Z", 480), "2027-01-01");
        assert_eq!(reporting_day("2024-02-28T16:00:00Z", 480), "2024-02-29");
        assert_eq!(reporting_day("2026-03-01T02:00:00Z", -330), "2026-02-28");
        // 坏时间戳退回前 10 位
        assert_eq!(reporting_day("not-a-timestamp", 480), "not-a-time");
        assert_eq!(reporting_day("2026-12-15", 480), "2026-12-15");
    }
}
