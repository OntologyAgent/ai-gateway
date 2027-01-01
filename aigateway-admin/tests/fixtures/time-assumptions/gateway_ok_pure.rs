// 合法纯解析/格式化样例（网关测试）：固定输入输出，不应命中 R1/R2/R4。
use chrono::DateTime;

#[test]
fn parse_fixed_timestamp() {
    let dt = DateTime::parse_from_rfc3339("2026-12-15T08:00:00Z").unwrap();
    assert_eq!(dt.format("%Y-%m-%d").to_string(), "2026-12-15");
}
