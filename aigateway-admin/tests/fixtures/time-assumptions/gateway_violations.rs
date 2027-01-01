// 时间假设检查器违规样例（网关测试）：R1–R4。
use std::sync::LazyLock;

use chrono::{Duration, Utc};

static TODAY: LazyLock<String> =
    LazyLock::new(|| Utc::now().format("%Y-%m-%d").to_string()); // r1-hit

#[test]
fn fixed_date_assert() {
    let now = Utc::now();
    assert_eq!(now.format("%Y-%m-%d").to_string(), "2027-01-01"); // r2-hit
}

#[test]
fn expiry_fixture() {
    let payload = ("expires_at", "2027-01-01T00:00:00Z"); // r3-hit
    assert_eq!(payload.1.len(), 20);
}

#[test]
fn near_threshold_fixture() {
    let expires_at = Utc::now() + Duration::seconds(5); // r4-hit
    assert!(expires_at > Utc::now());
}
