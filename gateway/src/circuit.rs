//! 单上游熔断器：三态（Closed / Open / HalfOpen）+ RAII 半开名额。
//!
//! **健康判定只看「能否拿到上游响应头」**，与重试边界一致；body 与流式阶段不计入。
//!
//! 用 std::sync::Mutex 做纳秒级短临界区，allow / record_* **全是同步方法**——
//! 从类型上杜绝「跨 .await 持锁」（NFR-002）。
//!
//! 结构参考 cc-switch circuit_breaker.rs（MIT）：三态 + HalfOpenPermitGuard，
//! 名额携带轮次号，上一轮探测晚到归还时不会误还这一轮的名额。

use std::collections::HashMap;
use std::sync::{Arc, Mutex, RwLock};
use std::time::Instant;

use crate::config::CircuitBreakerConfig;

/// 熔断器状态。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CircuitState {
    Closed,
    Open,
    HalfOpen,
}

impl std::fmt::Display for CircuitState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Closed => f.write_str("closed"),
            Self::Open => f.write_str("open"),
            Self::HalfOpen => f.write_str("half_open"),
        }
    }
}

#[derive(Debug)]
struct Inner {
    state: CircuitState,
    consecutive_failures: u32,
    consecutive_successes: u32,
    opened_at: Option<Instant>,
    /// 最近一次进入 Open 的墙钟时刻（Unix 秒）：给管理接口展示用。
    opened_at_unix: Option<i64>,
    /// 最近一次拿不到响应头的墙钟时刻（Unix 秒）。
    last_failure_at_unix: Option<i64>,
    half_open_round: u64,
    half_open_in_flight: u32,
}

/// 熔断器的只读快照：给 `GET /admin/circuits` 用。
///
/// 不含任何锁状态与内部字段；时间字段是墙钟 Unix 秒（由调用方转成 RFC 3339）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CircuitSnapshot {
    pub state: CircuitState,
    pub consecutive_failures: u32,
    pub consecutive_successes: u32,
    pub half_open_in_flight: u32,
    /// 最近一次进入 Open 的墙钟时刻（Unix 秒）；关闭后仍保留。
    pub opened_at_unix: Option<i64>,
    /// Open 状态下预计可以进行半开探测的墙钟时刻（Unix 秒）；非 Open 为 None。
    pub open_until_unix: Option<i64>,
    /// Open 且还没冷却完时的剩余毫秒；否则 None。
    pub cooldown_remaining_ms: Option<u64>,
    /// 最近一次失败的墙钟时刻（Unix 秒）。
    pub last_failure_at_unix: Option<i64>,
}

/// 进程内单个熔断器（单上游）。
#[derive(Debug)]
pub struct CircuitBreaker {
    inner: Mutex<Inner>,
    config: CircuitBreakerConfig,
}

/// 放行结果。guard 只在占用 HalfOpen 名额时存在，随请求持有，Drop 归还。
#[derive(Debug)]
pub struct Permit {
    pub allowed: bool,
    /// 持有即语义：名额靠 `Drop` 归还，字段本身不需要被读取。
    #[allow(dead_code)]
    pub guard: Option<HalfOpenPermitGuard>,
}

/// 持有一个 HalfOpen 探测名额，Drop 时归还**自己那一轮**的名额。
#[derive(Debug)]
pub struct HalfOpenPermitGuard {
    breaker: Arc<CircuitBreaker>,
    round: u64,
}

impl Drop for HalfOpenPermitGuard {
    fn drop(&mut self) {
        self.breaker.release_half_open(self.round);
    }
}

impl CircuitBreaker {
    pub fn new(config: CircuitBreakerConfig) -> Arc<Self> {
        Arc::new(Self {
            inner: Mutex::new(Inner {
                state: CircuitState::Closed,
                consecutive_failures: 0,
                consecutive_successes: 0,
                opened_at: None,
                opened_at_unix: None,
                last_failure_at_unix: None,
                half_open_round: 0,
                half_open_in_flight: 0,
            }),
            config,
        })
    }

    /// 只读快照：不改状态、不申请名额。给管理接口展示真实熔断状态用。
    pub fn snapshot(&self) -> CircuitSnapshot {
        let inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let (open_until_unix, cooldown_remaining_ms) = if inner.state == CircuitState::Open {
            let cooldown = self.config.open_cooldown;
            let until = inner
                .opened_at_unix
                .map(|secs| secs + cooldown.as_secs() as i64);
            let remaining = inner
                .opened_at
                .map(|opened| cooldown.saturating_sub(opened.elapsed()))
                .filter(|remaining| !remaining.is_zero())
                .map(|remaining| remaining.as_millis() as u64);
            (until, remaining)
        } else {
            (None, None)
        };
        CircuitSnapshot {
            state: inner.state,
            consecutive_failures: inner.consecutive_failures,
            consecutive_successes: inner.consecutive_successes,
            half_open_in_flight: inner.half_open_in_flight,
            opened_at_unix: inner.opened_at_unix,
            open_until_unix,
            cooldown_remaining_ms,
            last_failure_at_unix: inner.last_failure_at_unix,
        }
    }

    #[cfg(test)]
    pub fn state(&self) -> CircuitState {
        self.inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .state
    }

    #[cfg(test)]
    pub fn consecutive_failures(&self) -> u32 {
        self.inner
            .lock()
            .expect("circuit mutex")
            .consecutive_failures
    }

    /// 请求前调用。返回的 Permit 必须随请求持有到收尾。
    pub fn allow(self: &Arc<Self>) -> Permit {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        match inner.state {
            CircuitState::Closed => Permit {
                allowed: true,
                guard: None,
            },
            CircuitState::Open => {
                let cooled = inner
                    .opened_at
                    .map(|t| t.elapsed() >= self.config.open_cooldown)
                    .unwrap_or(true);
                if !cooled {
                    return Permit {
                        allowed: false,
                        guard: None,
                    };
                }
                inner.state = CircuitState::HalfOpen;
                inner.half_open_round += 1;
                inner.half_open_in_flight = 0;
                inner.consecutive_successes = 0;
                tracing::info!(from = "open", to = "half_open", "circuit");
                self.grant(&mut inner)
            }
            CircuitState::HalfOpen => self.grant(&mut inner),
        }
    }

    fn grant(self: &Arc<Self>, inner: &mut Inner) -> Permit {
        if inner.half_open_in_flight >= self.config.half_open_permits {
            return Permit {
                allowed: false,
                guard: None,
            };
        }
        inner.half_open_in_flight += 1;
        Permit {
            allowed: true,
            guard: Some(HalfOpenPermitGuard {
                breaker: Arc::clone(self),
                round: inner.half_open_round,
            }),
        }
    }

    /// 拿到上游响应头（含 4xx / 5xx）即算存活。一次客户端请求只调用一次。
    ///
    /// 返回 `true` 当且仅当本次成功把线路从半开转为关闭（半开探测恢复）。
    pub fn record_success(&self) -> bool {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        match inner.state {
            CircuitState::Closed => {
                inner.consecutive_failures = 0;
                false
            }
            CircuitState::HalfOpen => {
                inner.consecutive_failures = 0;
                inner.consecutive_successes += 1;
                if inner.consecutive_successes >= self.config.half_open_successes {
                    inner.state = CircuitState::Closed;
                    inner.consecutive_successes = 0;
                    // 离开 HalfOpen 后名额归还会被忽略，这里清掉计数，避免快照残留非零。
                    inner.half_open_in_flight = 0;
                    tracing::info!(from = "half_open", to = "closed", "circuit");
                    true
                } else {
                    false
                }
            }
            CircuitState::Open => false,
        }
    }

    /// 没拿到上游响应头。一次客户端请求只调用一次（send 内部重试不重复计数）。
    ///
    /// 返回 `true` 当且仅当本次失败把线路从半开转回打开（半开探测再熔断）。
    pub fn record_failure(&self) -> bool {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let now_unix = crate::time::unix_now();
        inner.last_failure_at_unix = Some(now_unix);
        match inner.state {
            CircuitState::Closed => {
                inner.consecutive_failures += 1;
                if inner.consecutive_failures >= self.config.failure_threshold {
                    inner.state = CircuitState::Open;
                    inner.opened_at = Some(Instant::now());
                    inner.opened_at_unix = Some(now_unix);
                    tracing::info!(from = "closed", to = "open", "circuit");
                }
                false
            }
            CircuitState::HalfOpen => {
                inner.state = CircuitState::Open;
                inner.opened_at = Some(Instant::now());
                inner.opened_at_unix = Some(now_unix);
                inner.consecutive_successes = 0;
                // 离开 HalfOpen 后名额归还会被忽略，这里清掉计数，避免快照残留非零。
                inner.half_open_in_flight = 0;
                tracing::info!(from = "half_open", to = "open", "circuit");
                true
            }
            CircuitState::Open => false,
        }
    }

    /// 归还某一轮的 HalfOpen 名额。轮次不符（已进入新一轮）或已不在 HalfOpen 时忽略。
    fn release_half_open(&self, round: u64) {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if inner.state == CircuitState::HalfOpen && inner.half_open_round == round {
            inner.half_open_in_flight = inner.half_open_in_flight.saturating_sub(1);
        }
    }
}

// ─── 多部署：按 key 分组的熔断器集合 ──────────────────────────────────────────

/// 一组熔断器，按 key 分开。
///
/// 为什么必须分开：熔断器的语义是「这家上游现在不行」。多部署时如果共用一个实例，
/// 一家挂了会让全部候选都显示 Open，故障转移直接失效——等于没做。
///
/// key 的取值：登记路径用 deployments 的主键；单上游兜底路径固定用 [DEFAULT_KEY]。
pub struct CircuitBreakers {
    config: RwLock<CircuitBreakerConfig>,
    map: Mutex<HashMap<String, Arc<CircuitBreaker>>>,
}

/// 单上游兜底路径的 key。带 `::` 前缀，运维不会这么给 deployment 起名。
pub const DEFAULT_KEY: &str = "::single-upstream::";

impl CircuitBreakers {
    pub fn new(config: CircuitBreakerConfig) -> Self {
        Self {
            config: RwLock::new(config),
            map: Mutex::new(HashMap::new()),
        }
    }

    /// 重载时更新阈值配置：新建的熔断器用新配置，已有熔断器保留当前状态。
    pub fn set_config(&self, config: CircuitBreakerConfig) {
        *self
            .config
            .write()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = config;
    }

    /// 取某个 key 的熔断器，没有就按当前配置建一个。
    ///
    /// 锁只保护 map 本身，不跨 .await；取到的 Arc 在锁外使用。
    pub fn for_key(&self, key: &str) -> Arc<CircuitBreaker> {
        let config = self
            .config
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clone();
        let mut map = self
            .map
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        map.entry(key.to_string())
            .or_insert_with(|| CircuitBreaker::new(config))
            .clone()
    }

    /// 当前熔断配置（只读副本）：给管理接口展示阈值用。
    pub fn config(&self) -> CircuitBreakerConfig {
        self.config
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clone()
    }

    /// 现有熔断器的只读快照，按 key 升序。
    ///
    /// 只看 map 里已有的条目——**不调用 `for_key`**：查询接口不得因为一次 GET 就创建熔断器或改状态。
    pub fn snapshots(&self) -> Vec<(String, CircuitSnapshot)> {
        let map = self
            .map
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut out: Vec<(String, CircuitSnapshot)> = map
            .iter()
            .map(|(key, breaker)| (key.clone(), breaker.snapshot()))
            .collect();
        out.sort_by(|a, b| a.0.cmp(&b.0));
        out
    }
}

impl std::fmt::Debug for CircuitBreakers {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let tracked = self
            .map
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .len();
        f.debug_struct("CircuitBreakers")
            .field("tracked", &tracked)
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn breaker(threshold: u32, cooldown_ms: u64) -> Arc<CircuitBreaker> {
        CircuitBreaker::new(CircuitBreakerConfig {
            failure_threshold: threshold,
            open_cooldown: Duration::from_millis(cooldown_ms),
            half_open_successes: 2,
            half_open_permits: 1,
        })
    }

    #[test]
    fn closed_allows_and_does_not_trip_below_threshold() {
        let b = breaker(3, 60_000);
        b.record_failure();
        b.record_failure();
        assert_eq!(b.state(), CircuitState::Closed);
        assert!(b.allow().allowed);
    }

    #[test]
    fn threshold_trips_to_open_and_rejects_without_touching_upstream() {
        let b = breaker(3, 60_000);
        for _ in 0..3 {
            b.record_failure();
        }
        assert_eq!(b.state(), CircuitState::Open);
        assert!(!b.allow().allowed, "Open 必须拒绝");
    }

    #[test]
    fn success_resets_consecutive_failures() {
        let b = breaker(3, 60_000);
        b.record_failure();
        b.record_failure();
        b.record_success();
        assert_eq!(b.consecutive_failures(), 0);
        b.record_failure();
        b.record_failure();
        assert_eq!(b.state(), CircuitState::Closed, "清零后不应达到阈值");
    }

    #[test]
    fn threshold_one_trips_on_first_failure() {
        let b = breaker(1, 60_000);
        b.record_failure();
        assert_eq!(b.state(), CircuitState::Open);
    }

    #[test]
    fn open_becomes_half_open_after_cooldown() {
        let b = breaker(1, 20);
        b.record_failure();
        assert!(!b.allow().allowed);
        std::thread::sleep(Duration::from_millis(30));
        let permit = b.allow();
        assert!(permit.allowed, "冷却后必须放行探测");
        assert_eq!(b.state(), CircuitState::HalfOpen);
        assert!(permit.guard.is_some(), "探测必须占用名额");
    }

    #[test]
    fn zero_cooldown_allows_immediate_probe() {
        let b = breaker(1, 0);
        b.record_failure();
        assert!(b.allow().allowed);
    }

    #[test]
    fn half_open_closes_after_success_threshold() {
        let b = breaker(1, 0);
        b.record_failure();
        let _p = b.allow();
        b.record_success();
        assert_eq!(b.state(), CircuitState::HalfOpen, "一次成功还不到阈值");
        b.record_success();
        assert_eq!(b.state(), CircuitState::Closed);
        assert!(b.allow().allowed);
    }

    #[test]
    fn half_open_failure_returns_to_open_immediately() {
        let b = breaker(1, 0);
        b.record_failure();
        let _p = b.allow();
        b.record_failure();
        assert_eq!(b.state(), CircuitState::Open);
    }

    #[test]
    fn half_open_permits_are_limited() {
        let b = breaker(1, 0);
        b.record_failure();
        let first = b.allow();
        assert!(first.allowed);
        assert!(!b.allow().allowed, "名额为 1 时第二个探测必须被拒");
    }

    #[test]
    fn dropping_guard_releases_permit() {
        let b = breaker(1, 0);
        b.record_failure();
        {
            let _permit = b.allow();
            assert!(!b.allow().allowed);
        }
        assert!(b.allow().allowed, "Drop 后名额必须归还");
    }

    #[test]
    fn stale_round_release_does_not_free_new_round() {
        let b = breaker(1, 0);
        b.record_failure();
        let old = b.allow();
        b.record_failure();
        let _new_round = b.allow();
        drop(old);
        assert!(!b.allow().allowed, "旧轮次归还不得释放新一轮名额");
    }

    #[test]
    fn snapshot_reports_closed_without_side_effects() {
        let b = breaker(3, 60_000);
        let before = b.snapshot();
        assert_eq!(before.state, CircuitState::Closed);
        assert_eq!(before.consecutive_failures, 0);
        assert!(before.opened_at_unix.is_none());
        assert!(before.open_until_unix.is_none());
        assert!(before.cooldown_remaining_ms.is_none());
        assert!(before.last_failure_at_unix.is_none());
        // 取快照不改状态、不占名额
        let _ = b.snapshot();
        assert!(b.allow().allowed);
    }

    #[test]
    fn snapshot_reports_open_times_and_last_failure() {
        let b = breaker(2, 60_000);
        let before = crate::time::unix_now();
        b.record_failure();
        let one = b.snapshot();
        assert_eq!(one.state, CircuitState::Closed);
        assert_eq!(one.consecutive_failures, 1);
        assert!(one.opened_at_unix.is_none());
        assert!(one.last_failure_at_unix.is_some_and(|t| t >= before));
        b.record_failure();
        let open = b.snapshot();
        assert_eq!(open.state, CircuitState::Open);
        assert_eq!(open.consecutive_failures, 2);
        assert!(open.opened_at_unix.is_some());
        let opened = open.opened_at_unix.expect("opened_at");
        assert_eq!(open.open_until_unix, Some(opened + 60));
        assert!(open
            .cooldown_remaining_ms
            .is_some_and(|ms| ms > 0 && ms <= 60_000));
        assert!(open.last_failure_at_unix.is_some());
    }

    #[test]
    fn snapshot_reports_half_open_and_no_remaining_after_cooldown() {
        let b = breaker(1, 30);
        b.record_failure();
        std::thread::sleep(Duration::from_millis(40));
        // 冷却过了但还没人来 allow：仍是 Open，剩余为 none，open_until 仍有值
        let cooled = b.snapshot();
        assert_eq!(cooled.state, CircuitState::Open);
        assert!(cooled.cooldown_remaining_ms.is_none());
        assert!(cooled.open_until_unix.is_some());
        let permit = b.allow();
        assert!(permit.allowed);
        let half = b.snapshot();
        assert_eq!(half.state, CircuitState::HalfOpen);
        assert_eq!(half.half_open_in_flight, 1);
        assert!(half.open_until_unix.is_none());
        assert!(half.cooldown_remaining_ms.is_none());
    }

    #[test]
    fn snapshots_do_not_create_breakers() {
        let breakers = CircuitBreakers::new(CircuitBreakerConfig {
            failure_threshold: 2,
            open_cooldown: Duration::from_secs(30),
            half_open_successes: 1,
            half_open_permits: 1,
        });
        assert!(breakers.snapshots().is_empty());
        let first = breakers.for_key("a");
        first.record_failure();
        let _ = breakers.for_key("b");
        let snaps = breakers.snapshots();
        assert_eq!(snaps.len(), 2);
        assert_eq!(snaps[0].0, "a");
        assert_eq!(snaps[0].1.consecutive_failures, 1);
        assert_eq!(snaps[1].0, "b");
        assert_eq!(snaps[1].1.state, CircuitState::Closed);
        // 再查一次不会多出条目
        assert_eq!(breakers.snapshots().len(), 2);
        assert_eq!(breakers.config().failure_threshold, 2);
    }

    #[test]
    fn half_open_success_clears_in_flight_in_snapshot() {
        let b = breaker(1, 0);
        b.record_failure();
        let permit = b.allow();
        assert_eq!(b.snapshot().half_open_in_flight, 1);
        b.record_success();
        assert_eq!(b.state(), CircuitState::HalfOpen);
        b.record_success();
        assert_eq!(b.state(), CircuitState::Closed);
        assert_eq!(b.snapshot().half_open_in_flight, 0);
        drop(permit);
        assert_eq!(b.snapshot().half_open_in_flight, 0);
    }

    #[test]
    fn half_open_failure_clears_in_flight_in_snapshot() {
        let b = breaker(1, 0);
        b.record_failure();
        let permit = b.allow();
        assert_eq!(b.snapshot().half_open_in_flight, 1);
        b.record_failure();
        assert_eq!(b.state(), CircuitState::Open);
        assert_eq!(b.snapshot().half_open_in_flight, 0);
        drop(permit);
        assert_eq!(b.snapshot().half_open_in_flight, 0);
    }

    #[test]
    fn poisoned_mutex_is_recovered() {
        let b = breaker(2, 60_000);
        let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = b.inner.lock().expect("lock for poison test");
            panic!("poison circuit mutex on purpose");
        }));
        assert!(poisoned.is_err());
        assert_eq!(b.snapshot().state, CircuitState::Closed);
        b.record_failure();
        assert_eq!(b.snapshot().consecutive_failures, 1);
        let permit = b.allow();
        assert!(permit.allowed);
    }

    #[test]
    fn poisoned_breaker_map_is_recovered() {
        let breakers = CircuitBreakers::new(CircuitBreakerConfig {
            failure_threshold: 2,
            open_cooldown: Duration::from_secs(30),
            half_open_successes: 1,
            half_open_permits: 1,
        });
        let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = breakers.map.lock().expect("lock map for poison test");
            panic!("poison circuit map on purpose");
        }));
        assert!(poisoned.is_err());
        assert!(breakers.snapshots().is_empty());
        let b = breakers.for_key("a");
        assert!(b.allow().allowed);
    }
}
