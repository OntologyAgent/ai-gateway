//! RFC 3339 UTC 时间戳（秒级）。
//!
//! 不引入 chrono / time 依赖：UTC 的 days → civil 用标准算法展开，几十行且可单测。
//! 用量事件的 ts 与身份上下文的建时都从这里取，口径只有一份。
//!
//! 格式化与解析是一对：[`rfc3339_from_unix`] 与 [`unix_from_rfc3339`] 互逆。
//! 库里带时区的时间（如密钥的到期时间）写入端用它校验和换算，读取端用**同一个**函数读——解析只有这一份。

// ─── RFC 3339 时间戳 ──────────────────────────────────────────────────────────
//
// 不引入 chrono / time 依赖：UTC 的 days → civil 用标准算法展开，几十行且可单测。

/// 当前 Unix 秒。
///
/// 时钟早于 1970 年时按 0 处理，与 [`rfc3339_now`] 同一种降级。
pub fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// 当前时间的 RFC 3339 UTC 形态（秒级），用于 UsageFact.ts。
pub fn rfc3339_now() -> String {
    rfc3339_from_unix(unix_now().max(0) as u64)
}

/// Unix 秒 → `YYYY-MM-DDTHH:MM:SSZ`。
pub fn rfc3339_from_unix(secs: u64) -> String {
    let days = (secs / 86_400) as i64;
    let sod = secs % 86_400;
    let (year, month, day) = civil_from_days(days);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        sod / 3600,
        (sod % 3600) / 60,
        sod % 60
    )
}

/// 带时区的 RFC 3339（`YYYY-MM-DDTHH:MM:SSZ` 或 `…±HH:MM`）→ Unix 秒。
///
/// 只认**秒级、带时区、年份四位**的写法，其余一律 `None`：
/// - 小数秒、不带时区、用空格代替 `T`、月日时只写一位，都算形状不对；
/// - 日期与时间逐项校验：2 月 30 日、平年 2 月 29 日、25 点、60 秒、越界的时区偏移都不认；
/// - `T` 与 `Z` 大小写都认（RFC 3339 允许）。
///
/// 与 [`rfc3339_from_unix`] 互逆：年份在 0000–9999 之间时，它产出的字符串这里一定解析回同一个秒数。
pub fn unix_from_rfc3339(text: &str) -> Option<i64> {
    // "YYYY-MM-DDTHH:MM:SS" 是 19 字节，后面跟 1 字节的 Z 或 6 字节的 ±HH:MM。
    if !text.is_ascii() {
        return None;
    }
    let bytes = text.as_bytes();
    let (date_time, offset) = match bytes.len() {
        20 | 25 => (&bytes[..19], &bytes[19..]),
        _ => return None,
    };
    let year = number(&date_time[0..4])?;
    let month = number(&date_time[5..7])?;
    let day = number(&date_time[8..10])?;
    let hour = number(&date_time[11..13])?;
    let minute = number(&date_time[14..16])?;
    let second = number(&date_time[17..19])?;
    if date_time[4] != b'-'
        || date_time[7] != b'-'
        || !date_time[10].eq_ignore_ascii_case(&b'T')
        || date_time[13] != b':'
        || date_time[16] != b':'
    {
        return None;
    }
    let offset_minutes = match offset {
        b"Z" | b"z" => 0,
        [sign, h1, h2, b':', m1, m2] => {
            if !matches!(sign, b'+' | b'-') {
                return None;
            }
            let offset_hour = number(&[*h1, *h2])?;
            let offset_minute = number(&[*m1, *m2])?;
            if offset_hour > 23 || offset_minute > 59 {
                return None;
            }
            let minutes = offset_hour * 60 + offset_minute;
            if *sign == b'-' {
                -minutes
            } else {
                minutes
            }
        }
        _ => return None,
    };
    if !(1..=12).contains(&month)
        || day < 1
        || day > i64::from(days_in_month(year, month as u32))
        || hour > 23
        || minute > 59
        || second > 59
    {
        return None;
    }
    Some(
        days_from_civil(year, month as u32, day as u32) * 86_400
            + hour * 3600
            + minute * 60
            + second
            - offset_minutes * 60,
    )
}

/// 固定长度的十进制数字串 → 整数。出现非数字即 `None`。
fn number(digits: &[u8]) -> Option<i64> {
    let mut value = 0;
    for &digit in digits {
        if !digit.is_ascii_digit() {
            return None;
        }
        value = value * 10 + i64::from(digit - b'0');
    }
    Some(value)
}

fn is_leap_year(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

/// 某年某月的天数。调用方保证 `month` 在 1..=12。
fn days_in_month(year: i64, month: u32) -> u32 {
    const DAYS: [u32; 12] = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    match (month, is_leap_year(year)) {
        (2, true) => 29,
        (month, _) => DAYS[(month - 1) as usize],
    }
}

/// Howard Hinnant 的 days-from-civil：公历日期 → 相对 1970-01-01 的天数（[`civil_from_days`] 的逆运算）。
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    // 把年份挪到 3 月开头，闰日就落在年末，之后每月的天数是规则的 31-30-31-30-… 五个月一循环。
    let year = if month <= 2 { year - 1 } else { year };
    let era = if year >= 0 { year } else { year - 399 } / 400;
    let yoe = year - era * 400;
    let march_index = if month > 2 { month - 3 } else { month + 9 } as i64;
    let day_of_year = (153 * march_index + 2) / 5 + i64::from(day) - 1;
    let day_of_era = yoe * 365 + yoe / 4 - yoe / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

/// Howard Hinnant 的 days-from-civil 逆运算；输入为相对 1970-01-01 的天数。
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 独立核对过的向量：2000-01-01T00:00:00Z。
    const UNIX_AT_2000: i64 = 946_684_800;

    #[test]
    fn zulu_suffix_parses_to_unix_seconds() {
        assert_eq!(unix_from_rfc3339("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(
            unix_from_rfc3339("2000-01-01T00:00:00Z"),
            Some(UNIX_AT_2000)
        );
    }

    #[test]
    fn positive_offset_is_subtracted_and_negative_added() {
        // 东八区的 08:00 就是协调世界时的 00:00。
        assert_eq!(unix_from_rfc3339("1970-01-01T08:00:00+08:00"), Some(0));
        assert_eq!(
            unix_from_rfc3339("2000-01-01T08:00:00+08:00"),
            Some(UNIX_AT_2000)
        );
        // 西五区的前一天 19:00 同理。
        assert_eq!(unix_from_rfc3339("1969-12-31T19:00:00-05:00"), Some(0));
        // 规格里点名的写法：2026-12-31T23:59:59+08:00 = 2026-12-31T15:59:59Z。
        assert_eq!(
            unix_from_rfc3339("2026-12-31T23:59:59+08:00"),
            unix_from_rfc3339("2026-12-31T15:59:59Z")
        );
        assert_eq!(
            unix_from_rfc3339("2026-12-31T23:59:59+08:00"),
            Some(1_798_732_799)
        );
    }

    #[test]
    fn leap_day_is_accepted_only_in_leap_years() {
        assert_eq!(
            unix_from_rfc3339("2000-02-29T00:00:00Z"),
            Some(UNIX_AT_2000 + 59 * 86_400)
        );
        assert_eq!(unix_from_rfc3339("2026-02-29T00:00:00Z"), None);
    }

    #[test]
    fn lowercase_designators_are_accepted() {
        assert_eq!(unix_from_rfc3339("1970-01-01t00:00:00z"), Some(0));
    }

    #[test]
    fn missing_or_fractional_or_malformed_input_is_rejected() {
        // 不带时区
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59"), None);
        // 小数秒
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59.500Z"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59Z "), None);
        // 日期非法
        assert_eq!(unix_from_rfc3339("2026-02-30T00:00:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-04-31T00:00:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-13-01T00:00:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-00-10T00:00:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-01-00T00:00:00Z"), None);
        // 时间越界
        assert_eq!(unix_from_rfc3339("2026-12-31T24:00:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:60:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:60Z"), None);
        // 时区偏移越界或残缺
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59+24:00"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59+08:60"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59+0800"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59+08"), None);
        // 形状不对
        assert_eq!(unix_from_rfc3339(""), None);
        assert_eq!(unix_from_rfc3339("not-a-timestamp"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31 23:59:59Z"), None);
        assert_eq!(unix_from_rfc3339("2026-1-1T00:00:00Z"), None);
        assert_eq!(unix_from_rfc3339("2026-12-31T23:59:59UTC"), None);
        assert_eq!(unix_from_rfc3339("２０２６-12-31T23:59:59Z"), None);
    }

    #[test]
    fn formatting_and_parsing_round_trip() {
        // 覆盖纪元、闰日、世纪边界与四位数年份的上界。
        for secs in [
            0u64,
            1,
            86_399,
            86_400,
            UNIX_AT_2000 as u64,
            (UNIX_AT_2000 + 59 * 86_400) as u64,
            951_825_600,     // 2000-02-29T12:00:00Z
            1_735_689_600,   // 2025-01-01T00:00:00Z
            1_798_732_799,   // 2026-12-31T15:59:59Z
            253_402_300_799, // 9999-12-31T23:59:59Z，四位数年份的上界
            4_102_444_800,   // 2100-01-01T00:00:00Z，世纪年 2100 不是闰年
        ] {
            let text = rfc3339_from_unix(secs);
            assert_eq!(
                unix_from_rfc3339(&text),
                Some(secs as i64),
                "往返必须一致: {text}"
            );
        }
    }

    #[test]
    fn unix_now_agrees_with_rfc3339_now() {
        // 两次取钟之间只可能过去极少几秒。
        let before = unix_now();
        let parsed = unix_from_rfc3339(&rfc3339_now()).expect("rfc3339_now 必须解析得回来");
        let after = unix_now();
        assert!(
            before <= parsed && parsed <= after,
            "{before} {parsed} {after}"
        );
    }
}
