//! 转换入口共用的流式 body：上游 SSE 字节 → 下游帧，旁路观测与用量，收尾恰好一次。
//!
//! 为什么泛型：chat 与 responses 的流式 body 除了「失败帧长什么样」之外逐字相同。
//! 差异收进 [`ConverterDrive`]——转换器怎么喂、失败帧怎么产出，由各协议自己声明；
//! 骨架只认三件事：已产出的事件照发、失败只写一帧、收尾只在 Drop。
//!
//! **不补造**：失败帧写完即关流，不补终止 chunk / 终止事件、不补 `[DONE]`；
//! 已经正常结束（终止帧已发出）就不再补失败帧——成功就是成功。

use std::{
    cell::Cell,
    collections::VecDeque,
    pin::Pin,
    task::{Context, Poll},
    time::Instant,
};

use axum::body::Bytes;
use futures_util::{ready, Stream};

use crate::{
    app::UsageContext,
    observe::Outcome,
    stream_finish::StreamFinish,
    wire::diagnostics::{self, DiagnosticBatch},
    wire::framing::{StreamEvent, StreamOutcome},
};

/// 一次喂入（或收尾、或传输错误）的产出。
///
/// 事件先给客户端；`failure_frame` 存在时写**一帧**失败帧然后关流。
pub struct FeedOutcome {
    pub events: Vec<StreamEvent>,
    pub failure_frame: Option<String>,
}

/// 流式转换器的驱动接口：骨架（[`StreamBody`]）只通过它碰转换器。
///
/// 协议差异在这里收口：
/// - `feed` / `finish`：产出事件与失败帧；
/// - `on_transport_error`：上游传输错误怎么办——chat 不动转换器、直接给一帧截断信封；
///   responses 走 `finish`，由转换器交出 `stream_truncated` 失败帧。
pub trait ConverterDrive: Send {
    fn feed(&mut self, bytes: &[u8]) -> FeedOutcome;
    fn finish(&mut self) -> FeedOutcome;
    fn on_transport_error(&mut self) -> FeedOutcome;
    /// 流的结局。
    fn outcome(&self) -> StreamOutcome;
    /// 是否已正常结束（终止帧已发出）。
    fn is_finished(&self) -> bool;
    /// 是否已出错（上游错误 / 分帧失败 / 提前断流）。
    fn is_failed(&self) -> bool;
    /// 按格式对取走累计的诊断批次（链式转换器两段各自成批）。
    fn take_diagnostics(&mut self) -> Vec<DiagnosticBatch>;
    /// 诊断落盘时是否附带同请求的 `request_id`（仅 OpenAI Chat 入口声明 `true`；
    /// 其余入口维持 #312 契约，不带请求编号）。
    fn diagnostics_carry_request_id(&self) -> bool {
        false
    }
}

/// 流式 body 的旁路状态：观测、用量、熔断名额。
pub struct StreamSide {
    pub request_id: String,
    /// **仅路径**，不含 query。
    pub path: String,
    pub started: Instant,
    pub upstream_ms: u64,
    pub usage: Option<UsageContext>,
    /// `Some` = 名额随流持有，Drop 时归还（客户端断连也归还）。
    pub permit: Option<crate::circuit::Permit>,
}

/// 流式转换的下游 body：驱动上游字节 → 下游帧。
///
/// **收尾只有一处**（Drop）：落诊断、落用量事件、归还熔断名额。
/// 正常结束、上游出错、客户端断连都走这一条路——所以「恰好收尾一次」是结构保证的。
pub struct StreamBody<C: ConverterDrive> {
    /// 上游字节流。
    inner: Pin<Box<dyn Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    /// 协议的流式状态机（分帧 + 事件转换），经 trait 驱动。
    drive: C,
    /// 收尾凭据：观测、用量、熔断名额由共享的 `StreamFinish` 统一收尾。
    finish: StreamFinish,
    /// 已排好队、还没写给客户端的下游帧。
    pending: VecDeque<Bytes>,
    /// 上游已结束（不再 poll）。
    upstream_done: bool,
    /// 已经写过失败帧（失败路径只写一帧）。
    failure_sent: bool,
    /// 首字节时刻。
    first_byte_at: Option<Instant>,
    /// 结局；None = 还没定（Drop 时按客户端断连处理）。
    outcome: Cell<Option<Outcome>>,
}

impl<C: ConverterDrive> StreamBody<C> {
    pub fn new(
        inner: impl Stream<Item = Result<Bytes, reqwest::Error>> + Send + 'static,
        drive: C,
        side: StreamSide,
        status: u16,
    ) -> Self {
        let StreamSide {
            request_id,
            path,
            started,
            upstream_ms,
            usage,
            permit,
        } = side;
        Self {
            inner: Box::pin(inner),
            drive,
            finish: StreamFinish {
                request_id,
                path,
                started,
                status,
                upstream_ms: Some(upstream_ms),
                usage,
                accumulator: crate::usage::stream::StreamUsageAccumulator::new(),
                permit,
            },
            pending: VecDeque::new(),
            upstream_done: false,
            failure_sent: false,
            first_byte_at: None,
            outcome: Cell::new(None),
        }
    }

    /// 吸收一批上游事件：帧排队给客户端，事件原文喂给用量累加器。
    fn absorb(&mut self, events: Vec<StreamEvent>) {
        for event in events {
            // 用量：在**上游事件原文**上提取。事件原文不含结尾空行，补回两个换行
            // 让累加器只做它擅长的「按事件取 usage」——全链路仍然只有转换器一套分帧。
            let mut raw = event.raw;
            raw.push_str("\n\n");
            self.finish.push_usage(raw.as_bytes());
            for frame in event.frames {
                self.pending.push_back(Bytes::from(frame));
            }
        }
    }

    /// 写**一帧**失败帧，然后关流。
    ///
    /// 失败帧由转换器产出（序号连续 / 信封形状由协议定）；这里只负责「只写一帧」
    /// 与「已经成功就不再补」两条纪律。
    fn push_failure(&mut self, frame: String) {
        if self.failure_sent || frame.is_empty() {
            return;
        }
        // 已经正常结束（终止事件与 `[DONE]` 已发出）就不再补失败帧——成功就是成功。
        if self.drive.is_finished() {
            return;
        }
        self.failure_sent = true;
        self.outcome.set(Some(Outcome::UpstreamError));
        self.pending.push_back(Bytes::from(frame));
    }

    /// 吸收一次产出：事件照发，失败帧补上（若有）。
    fn deliver(&mut self, result: FeedOutcome) {
        self.absorb(result.events);
        if let Some(frame) = result.failure_frame {
            self.push_failure(frame);
        }
    }

    /// 上游结束（EOF **或**传输错误）：收尾恰好一次。
    fn finish_upstream(&mut self, result: FeedOutcome) {
        self.deliver(result);
        self.upstream_done = true;
        if self.outcome.get().is_none() {
            self.outcome.set(Some(match self.drive.outcome() {
                StreamOutcome::Finished => Outcome::Completed,
                _ => Outcome::UpstreamError,
            }));
        }
    }
}

// Unpin：转换器都是纯数据结构（分帧器 / 编码器 / 状态），字段层面天然 Unpin；
// get_mut 需要 Self: Unpin，这里把约束落在实现上而不是 trait 上。
impl<C: ConverterDrive + Unpin> Stream for StreamBody<C> {
    type Item = Result<Bytes, std::io::Error>;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.get_mut();
        loop {
            if let Some(frame) = this.pending.pop_front() {
                return Poll::Ready(Some(Ok(frame)));
            }
            if this.upstream_done {
                return Poll::Ready(None);
            }
            match ready!(this.inner.as_mut().poll_next(cx)) {
                Some(Ok(chunk)) => {
                    if this.first_byte_at.is_none() {
                        this.first_byte_at = Some(Instant::now());
                    }
                    let result = this.drive.feed(&chunk);
                    // 先把已产出事件的帧照常写给客户端，再写唯一一帧失败帧。
                    this.deliver(result);
                    if this.failure_sent {
                        // 失败即关流：不再读上游。
                        this.upstream_done = true;
                    }
                }
                Some(Err(_)) => {
                    // 上游传输错误：不把 io 错误原文传给下游（可能含 URL），
                    // 怎么收尾由协议的 `on_transport_error` 定。
                    let result = this.drive.on_transport_error();
                    this.finish_upstream(result);
                }
                None => {
                    // 上游 EOF：**必须**收尾一次。
                    let result = this.drive.finish();
                    this.finish_upstream(result);
                }
            }
        }
    }
}

impl<C: ConverterDrive> Drop for StreamBody<C> {
    fn drop(&mut self) {
        // 没走到过结局 → 客户端断连；但转换器已经标了失败的话，那是上游的问题，
        // 不能记到客户端头上；已经正常结束（终止帧已发出）算完成。
        let recorded = self.outcome.get();
        let outcome = recorded.unwrap_or(if self.drive.is_failed() {
            Outcome::UpstreamError
        } else if self.drive.is_finished() {
            Outcome::Completed
        } else {
            Outcome::ClientDisconnected
        });
        // 诊断落盘：独立 JSON 日志行。Chat 入口带 `request_id`（同 `StreamSide.request_id`），
        // 其余入口不带。
        let carry_request_id = self.drive.diagnostics_carry_request_id();
        let request_id = self.finish.request_id.clone();
        let batches = self.drive.take_diagnostics();
        // 收尾统一走 `StreamFinish`：观测行 → 诊断落盘 → 用量收尾 → 归还熔断名额。
        self.finish.finish_with(self.first_byte_at, outcome, || {
            let request_id = carry_request_id.then_some(request_id.as_str());
            for batch in &batches {
                diagnostics::emit_all_with_formats(
                    &batch.diagnostics,
                    batch.source_format,
                    batch.target_format,
                    request_id,
                );
            }
        });
    }
}
