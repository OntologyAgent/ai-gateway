//! 流式响应收尾的共享实现：观测行 + 用量事件 + 熔断名额归还。
//!
//! 原生直通（`forward::ObservedStream`）与转换流式（`pipeline::stream::StreamBody`）
//! 的中途行为不同，但收尾必须一致：一次请求恰好一条 `RequestObservation`、
//! 一次用量收尾、一次名额归还（含客户端断连时）。这里只收口这一段。

use std::time::Instant;

use crate::{
    app::UsageContext,
    circuit::Permit,
    observe::{self, Outcome, RequestObservation},
    usage::stream::StreamUsageAccumulator,
};

/// 流式收尾凭据：随流持有；`finish` 由 body 的 `Drop` 恰好调用一次。
pub(crate) struct StreamFinish {
    pub(crate) request_id: String,
    pub(crate) path: String,
    pub(crate) started: Instant,
    pub(crate) status: u16,
    pub(crate) upstream_ms: Option<u64>,
    pub(crate) usage: Option<UsageContext>,
    pub(crate) accumulator: StreamUsageAccumulator,
    pub(crate) permit: Option<Permit>,
}

impl StreamFinish {
    /// 旁路喂一段只读字节给滚动用量汇总器。
    pub(crate) fn push_usage(&mut self, bytes: &[u8]) {
        self.accumulator.push(bytes);
    }

    /// 收尾：落一条观测行、收尾用量、归还熔断名额。
    pub(crate) fn finish(&mut self, first_byte_at: Option<Instant>, outcome: Outcome) {
        self.finish_with(first_byte_at, outcome, || {});
    }

    /// 收尾，并在观测行发出后、用量收尾前执行 `after_observation`（转换流式用于落诊断）。
    pub(crate) fn finish_with(
        &mut self,
        first_byte_at: Option<Instant>,
        outcome: Outcome,
        after_observation: impl FnOnce(),
    ) {
        let first_byte_ms =
            first_byte_at.map(|t| t.duration_since(self.started).as_millis() as u64);
        observe::emit(&RequestObservation {
            request_id: self.request_id.clone(),
            path: self.path.clone(),
            stream: true,
            status: self.status,
            upstream_ms: self.upstream_ms,
            total_ms: self.started.elapsed().as_millis() as u64,
            first_byte_ms,
            outcome,
        });
        after_observation();
        if let Some(mut u) = self.usage.take() {
            let (model, usage) = std::mem::take(&mut self.accumulator).finish();
            u.record.served_model = model;
            u.record.usage = usage;
            u.finish(self.started, first_byte_ms, self.status);
        }
        drop(self.permit.take());
    }
}
