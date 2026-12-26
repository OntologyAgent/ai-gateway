//! 版本与进程启动时刻：\`GET /admin/version\` 的数据源（规划 M0.1）。
//!
//! - \`VERSION\` / \`BUILD_COMMIT\` 是编译期常量。提交号由 \`build.rs\` 注入：容器构建从构建参数
//!   \`GATEWAY_BUILD_COMMIT\` 取（镜像里没有 \`.git\`），本地构建取 \`git rev-parse HEAD\`，
//!   工作区带未提交改动时是 \`<sha>-dirty\`，拿不到就是 \`unknown\`。
//! - 启动时刻在 \`main\` 第一行 \`record_start()\` 记一次：墙钟用 \`SystemTime\`（给人看），
//!   运行时长用 \`Instant\`（单调，系统改时间不会让「已运行」倒退或跳变）。
//! - 只读：全部来自进程自身，不读库、不碰上游、不触发任何外部请求。

use std::sync::OnceLock;
use std::time::{Instant, SystemTime};

/// 包版本（\`Cargo.toml\` 的 \`version\`）。
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// 构建提交号，形如 40 位十六进制、\`<sha>-dirty\` 或 \`unknown\`（见 \`build.rs\`）。
pub const BUILD_COMMIT: &str = env!("GATEWAY_BUILD_COMMIT");

struct ProcessStart {
    at: SystemTime,
    instant: Instant,
}

static START: OnceLock<ProcessStart> = OnceLock::new();

/// 进程入口调用一次。重复调用保留第一次——「启动时刻」是进程起来那一刻，不是最后一次调用。
pub fn record_start() {
    let _ = START.set(ProcessStart {
        at: SystemTime::now(),
        instant: Instant::now(),
    });
}

/// 启动时刻，RFC 3339 UTC（秒级）；\`record_start\` 没被调用过则是 \`None\`。
fn started_at_from(start: Option<&ProcessStart>) -> Option<String> {
    let start = start?;
    start
        .at
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()
        .map(|d| crate::time::rfc3339_from_unix(d.as_secs()))
}

fn uptime_seconds_from(start: Option<&ProcessStart>) -> Option<u64> {
    Some(start?.instant.elapsed().as_secs())
}

pub fn started_at() -> Option<String> {
    started_at_from(START.get())
}

/// 已运行秒数（单调时钟）；\`record_start\` 没被调用过则是 \`None\`。
pub fn uptime_seconds() -> Option<u64> {
    uptime_seconds_from(START.get())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 本地构建是提交号（可带 -dirty）；源码包 / 无 git 环境是 unknown。其它形态都算错。
    #[test]
    fn build_commit_is_sha_or_unknown() {
        let bare = BUILD_COMMIT.strip_suffix("-dirty").unwrap_or(BUILD_COMMIT);
        assert!(
            bare == "unknown"
                || ((7..=64).contains(&bare.len()) && bare.bytes().all(|b| b.is_ascii_hexdigit())),
            "build_commit 形态不对: {BUILD_COMMIT}"
        );
    }

    #[test]
    fn start_is_recorded_once_and_uptime_is_monotonic() {
        record_start();
        let started = started_at().expect("record_start 之后能取到启动时刻");
        assert_eq!(started.len(), 20, "RFC 3339 秒级: {started}");
        assert!(started.ends_with('Z'), "必须是 UTC: {started}");
        let first = uptime_seconds().expect("record_start 之后能取到运行时长");
        assert!(uptime_seconds().unwrap() >= first, "运行时长不能倒退");
    }

    #[test]
    fn before_record_start_values_are_none() {
        assert!(started_at_from(None).is_none());
        assert!(uptime_seconds_from(None).is_none());
    }
}
