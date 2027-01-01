// 时间假设检查器负例：gateway/src 非测试模块不在扫描范围，不应命中。
pub fn fixture_clock_expression() -> String {
    let now = chrono::Utc::now();
    let expires_at = chrono::Utc::now() + chrono::Duration::seconds(5);
    format!(
        "{} {} 2027-01-01T00:00:00Z",
        now.format("%Y-%m-%d"),
        expires_at
    )
}
