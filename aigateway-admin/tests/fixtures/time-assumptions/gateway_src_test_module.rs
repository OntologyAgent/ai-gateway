# 时间假设检查器违规样例：gateway/src 内的 #[cfg(test)] 测试模块应被扫描。
#[cfg(test)]
mod tests {
    use chrono::{Duration, Utc};

    #[test]
    fn near_threshold_inside_src_test_module() {
        let expires_at = Utc::now() + Duration::seconds(5); // r4-src-test-hit
        assert!(expires_at > Utc::now());
    }
}
