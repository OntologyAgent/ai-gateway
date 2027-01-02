//! 用量事件的旁路投递：有界 `try_send`，满则丢弃并计数，**绝不阻塞请求路径**。
//!
//! 依据：LiteLLM `host/src/observation.rs` 的 `ObservationSender`——观测不能拖慢转发。
//! v1 不算费用；若将来用于计费，必须另设可靠投递与补账机制，不能把可丢弃队列当唯一账本。

use std::panic::AssertUnwindSafe;
use std::sync::{
    atomic::{AtomicU64, Ordering},
    Arc,
};

use futures_util::FutureExt;

use tokio::sync::mpsc;

use super::{Finish, UsageFact};
use crate::identity::{OrgKind, SubjectKind};

/// 事件投递口。克隆廉价（内部是 channel sender + 计数器）。
#[derive(Clone)]
pub struct ObservationSender {
    sender: mpsc::Sender<UsageFact>,
    /// 总丢弃数（队列满 + 通道已关），保持既有 `dropped` 日志口径。
    dropped: Arc<AtomicU64>,
    /// 「通道已关」的丢弃数（消费者不存在 / 已退出）；其余丢弃都是队列满。
    closed: Arc<AtomicU64>,
    missing_model: Arc<AtomicU64>,
    attribution_discards: Arc<AtomicU64>,
}

impl ObservationSender {
    /// 按配置容量建通道。容量由 `GATEWAY_USAGE_QUEUE_CAPACITY` 决定。
    pub fn channel(capacity: usize) -> (Self, mpsc::Receiver<UsageFact>) {
        let (sender, receiver) = mpsc::channel(capacity);
        (
            Self {
                sender,
                dropped: Arc::new(AtomicU64::new(0)),
                closed: Arc::new(AtomicU64::new(0)),
                missing_model: Arc::new(AtomicU64::new(0)),
                attribution_discards: Arc::new(AtomicU64::new(0)),
            },
            receiver,
        )
    }

    /// 投递一条事件。队列满或通道已关 → 丢弃并分别计数；**这里没有任何 `await`**。
    pub fn emit(&self, fact: UsageFact) {
        match self.sender.try_send(fact) {
            Ok(()) => {}
            Err(mpsc::error::TrySendError::Full(_)) => {
                self.dropped.fetch_add(1, Ordering::Relaxed);
            }
            Err(mpsc::error::TrySendError::Closed(_)) => {
                self.dropped.fetch_add(1, Ordering::Relaxed);
                self.closed.fetch_add(1, Ordering::Relaxed);
            }
        }
    }

    /// 收尾一个请求：有事件就投递，缺模型就只计数（不编造模型名）。
    pub fn finish(&self, result: Finish) {
        match result {
            Finish::Fact(fact) => self.emit(*fact),
            Finish::MissingModel => {
                self.missing_model.fetch_add(1, Ordering::Relaxed);
            }
        }
    }

    pub fn dropped_events(&self) -> u64 {
        self.dropped.load(Ordering::Relaxed)
    }

    pub fn missing_model_events(&self) -> u64 {
        self.missing_model.load(Ordering::Relaxed)
    }

    /// 累加「非法非空归属值被丢弃」的次数（只用于统计与排查，请求不因此失败）。
    pub fn add_attribution_discards(&self, n: u64) {
        if n > 0 {
            self.attribution_discards.fetch_add(n, Ordering::Relaxed);
        }
    }

    pub fn attribution_discards(&self) -> u64 {
        self.attribution_discards.load(Ordering::Relaxed)
    }

    /// 队列快照（容量、当前排队条数），供 `/admin/usage-health` 只读观察。
    pub fn queue_snapshot(&self) -> (usize, usize) {
        let capacity = self.sender.max_capacity();
        let available = self.sender.capacity();
        (capacity, capacity.saturating_sub(available))
    }

    /// 计数快照（总丢弃、通道已关丢弃、缺模型、归属丢弃），供周期日志与停机摘要使用。
    pub fn counters(&self) -> (u64, u64, u64, u64) {
        (
            self.dropped_events(),
            self.closed.load(Ordering::Relaxed),
            self.missing_model_events(),
            self.attribution_discards(),
        )
    }
}

/// 消费者：把事件交给可替换的落地端。
///
/// 消费者失败（含 sink panic）只影响观测，不影响请求；通道关闭（装配点 drop 了 sender）即退出。
pub async fn consume_with_sink(
    mut receiver: mpsc::Receiver<UsageFact>,
    sink: std::sync::Arc<dyn super::sink::UsageSink>,
) {
    while let Some(fact) = receiver.recv().await {
        // 单条落地 panic 不能带走整个消费者任务：隔离后继续收下一条。
        if AssertUnwindSafe(sink.record(&fact))
            .catch_unwind()
            .await
            .is_err()
        {
            tracing::warn!(error = "sink panicked", "usage_sink_write_failed");
        }
    }
}

pub(crate) fn subject_kind(kind: SubjectKind) -> &'static str {
    match kind {
        SubjectKind::Person => "person",
        SubjectKind::Agent => "agent",
        SubjectKind::Team => "team",
    }
}

pub(crate) fn org_kind(kind: OrgKind) -> &'static str {
    match kind {
        OrgKind::Internal => "internal",
        OrgKind::External => "external",
    }
}

impl UsageFact {
    /// 事件的 JSON 形态。用 `serde_json`（已是生产依赖）而不是 derive `Serialize`，
    /// 避免为了序列化新增 `serde` 直接依赖。
    ///
    /// 日志里它是一个字符串字段；下游报表系统解析一次即可。null 与 0 严格区分。
    pub fn to_json_line(&self) -> String {
        let attr = &self.attributions;
        serde_json::json!({
            "ts": self.ts,
            "request_id": self.request_id,
            "tenant_id": self.tenant_id,
            "virtual_key_id": self.virtual_key_id,
            "subject_kind": subject_kind(self.subject_kind),
            "subject_id": self.subject_id,
            "org_id": self.org_id,
            "org_kind": org_kind(self.org_kind),
            "user_id": self.user_id,
            "team_id": self.team_id,
            "agent_id": self.agent_id,
            "project_id": attr.project.value,
            "project_source": attr.project.source.map(|s| s.as_str()),
            "application_id": attr.application.value,
            "application_source": attr.application.source.map(|s| s.as_str()),
            "tool_id": attr.tool.value,
            "tool_source": attr.tool.source.map(|s| s.as_str()),
            "provider": self.provider,
            "endpoint_id": self.endpoint_id,
            "model": self.model,
            "tokens_in": self.usage.tokens_in,
            "tokens_out": self.usage.tokens_out,
            "cached_tokens": self.usage.cached_tokens,
            "usage_state": self.usage_state.as_str(),
            "latency_ms": self.latency_ms,
            "ttft_ms": self.ttft_ms,
            "status_code": self.status_code,
            "upstream_attempts": self.upstream_attempts,
            "circuit_probe": self.circuit_probe.map(|probe| probe.as_str()),
            "key_type": self.key_type.as_str(),
            "key_project_id": self.key_project_id,
        })
        .to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::identity::{KeyType, Organization, Subject, VirtualKey};
    use crate::usage::{merge_attributions, CallRecord, RequestAttributionInput, TokenUsage};

    fn fact() -> UsageFact {
        let key = VirtualKey {
            id: "k1".into(),
            tenant: "t1".into(),
            active: true,
            default_project_ref: Some("proj-key".into()),
            default_application_ref: None,
            default_tool_ref: None,
            model_allowlist: None,
        };
        let (attributions, discards) = merge_attributions(RequestAttributionInput::default(), &key);
        let resolved = crate::identity::ResolvedKey {
            key,
            subject: Subject {
                id: "u1".into(),
                tenant: "t1".into(),
                subject_type: SubjectKind::Person,
                organization_ref: "o1".into(),
                active: true,
            },
            organization: Organization {
                id: "o1".into(),
                tenant: "t1".into(),
                org_type: OrgKind::Internal,
                active: true,
            },
            user_ref: Some("u1".into()),
            team_ref: None,
            project_ref: None,
            agent_ref: None,
            key_type: KeyType::Personal,
            organization_model_limit: None,
            team_model_limit: None,
            project_model_limit: None,
        };
        let mut record = CallRecord::new(
            "2026-12-08T00:00:00Z".into(),
            "req-1".into(),
            resolved,
            attributions,
            discards,
        );
        record.served = true;
        record.upstream_host = Some("api.deepseek.com".into());
        record.served_model = Some("deepseek-chat".into());
        record.usage = TokenUsage {
            tokens_in: Some(0),
            tokens_out: Some(0),
            cached_tokens: None,
        };
        match record.finish(12, Some(3), 200) {
            Finish::Fact(f) => *f,
            other => panic!("expected fact: {other:?}"),
        }
    }

    #[test]
    fn json_line_keeps_identity_attribution_and_usage() {
        let line = fact().to_json_line();
        let value: serde_json::Value = serde_json::from_str(&line).expect("valid json");
        assert_eq!(value["tenant_id"], "t1");
        assert_eq!(value["virtual_key_id"], "k1");
        assert_eq!(value["subject_kind"], "person");
        assert_eq!(value["org_kind"], "internal");
        assert_eq!(value["user_id"], "u1");
        assert_eq!(value["team_id"], serde_json::Value::Null);
        assert_eq!(value["agent_id"], serde_json::Value::Null);
        assert_eq!(value["project_id"], "proj-key");
        assert_eq!(value["project_source"], "key");
        assert_eq!(value["application_id"], serde_json::Value::Null);
        assert_eq!(value["application_source"], serde_json::Value::Null);
        assert_eq!(value["provider"], "api.deepseek.com");
        assert_eq!(value["usage_state"], "captured");
        assert_eq!(value["status_code"], 200);
        assert_eq!(value["ttft_ms"], 3);
    }

    #[test]
    fn real_zero_tokens_are_not_null() {
        let line = fact().to_json_line();
        let value: serde_json::Value = serde_json::from_str(&line).expect("valid json");
        assert_eq!(value["tokens_in"], 0, "真实 0 值不得写成 null");
        assert_eq!(value["tokens_out"], 0);
        assert_eq!(value["cached_tokens"], serde_json::Value::Null);
    }

    #[test]
    fn json_line_contains_no_secret_or_body_shape() {
        let line = fact().to_json_line();
        for banned in [
            "authorization",
            "x-api-key",
            "key_hash",
            "request_body",
            "response_body",
        ] {
            assert!(!line.contains(banned), "不得出现 {banned}: {line}");
        }
    }

    #[tokio::test]
    async fn full_queue_drops_and_counts_without_blocking() {
        let (sender, _receiver) = ObservationSender::channel(1);
        // 不取走事件，队列容量 1：第一条进得去，之后全部丢弃。
        sender.emit(fact());
        for _ in 0..5 {
            sender.emit(fact());
        }
        assert_eq!(sender.dropped_events(), 5);
        assert_eq!(sender.missing_model_events(), 0);
    }

    #[tokio::test]
    async fn queue_snapshot_reports_capacity_and_queued() {
        let (sender, mut receiver) = ObservationSender::channel(3);
        assert_eq!(sender.queue_snapshot(), (3, 0));
        sender.emit(fact());
        sender.emit(fact());
        assert_eq!(sender.queue_snapshot(), (3, 2));
        let _ = receiver.recv().await;
        assert_eq!(sender.queue_snapshot(), (3, 1));
    }

    #[tokio::test]
    async fn missing_model_only_counts() {
        let (sender, _receiver) = ObservationSender::channel(4);
        sender.finish(Finish::MissingModel);
        assert_eq!(sender.missing_model_events(), 1);
        assert_eq!(sender.dropped_events(), 0);
    }

    #[tokio::test]
    async fn consumer_writes_every_event() {
        let (sender, receiver) = ObservationSender::channel(4);
        sender.emit(fact());
        drop(sender);
        // 通道关闭后消费者自然退出，不会挂住停机。
        consume_with_sink(receiver, std::sync::Arc::new(crate::usage::sink::LogSink)).await;
    }

    #[tokio::test]
    async fn closed_channel_is_counted_separately_from_full() {
        let (sender, receiver) = ObservationSender::channel(1);
        drop(receiver);
        sender.emit(fact());
        assert_eq!(sender.dropped_events(), 1);
        let (dropped, closed, missing, discards) = sender.counters();
        assert_eq!((dropped, closed, missing, discards), (1, 1, 0, 0));
    }

    struct PanicOnceSink {
        calls: Arc<AtomicU64>,
        recorded: Arc<AtomicU64>,
    }

    impl crate::usage::sink::UsageSink for PanicOnceSink {
        fn record<'a>(
            &'a self,
            _fact: &'a UsageFact,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send + 'a>> {
            Box::pin(async move {
                if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                    panic!("sink panic on first event");
                }
                self.recorded.fetch_add(1, Ordering::SeqCst);
            })
        }
    }

    #[tokio::test]
    async fn consumer_survives_sink_panic_and_keeps_draining() {
        let (sender, receiver) = ObservationSender::channel(4);
        let calls = Arc::new(AtomicU64::new(0));
        let recorded = Arc::new(AtomicU64::new(0));
        let sink = Arc::new(PanicOnceSink {
            calls: Arc::clone(&calls),
            recorded: Arc::clone(&recorded),
        });
        let consumer = tokio::spawn(consume_with_sink(receiver, sink));
        sender.emit(fact());
        sender.emit(fact());
        drop(sender);
        consumer.await.expect("consumer task");
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert_eq!(recorded.load(Ordering::SeqCst), 1);
    }
}
