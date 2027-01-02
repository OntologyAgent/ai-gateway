//! 用量事件的落地端（可替换存储层）。
//!
//! 边界：只负责把一条已构造好的 `UsageFact` 写到某个存储；不改变事件内容、
//! 不参与归属计算、不影响请求路径（消费者是旁路任务）。
//!
//! 可替换性：`UsageSink` 是唯一契约；新增存储只加一个实现 + 一个配置变体，
//! 入口与语义层都不动。

use std::future::Future;
use std::path::Path;
use std::pin::Pin;
use std::sync::atomic::{AtomicI32, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Instant;

use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;

use super::sender::{org_kind, subject_kind};
use super::{UsageFact, UsageState};

/// 存储层契约。返回 boxed future 以便 `Arc<dyn UsageSink>` 可用。
pub trait UsageSink: Send + Sync {
    fn record<'a>(&'a self, fact: &'a UsageFact) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>>;
}

/// 结构化日志：v1 的默认行为，保持不变。
pub struct LogSink;

impl UsageSink for LogSink {
    fn record<'a>(&'a self, fact: &'a UsageFact) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>> {
        tracing::info!(usage_fact = %fact.to_json_line(), "usage_fact");
        Box::pin(async {})
    }
}

/// SQLite 写库指标（M13.4 容量与性能）：只做计数，不含任何事件内容。
#[derive(Default)]
pub struct UsageWriteMetrics {
    count: AtomicU64,
    failed: AtomicU64,
    last_ms: AtomicU64,
    max_ms: AtomicU64,
}

impl UsageWriteMetrics {
    pub fn observe(&self, elapsed_ms: u64, ok: bool) {
        self.count.fetch_add(1, Ordering::Relaxed);
        if !ok {
            self.failed.fetch_add(1, Ordering::Relaxed);
        }
        self.last_ms.store(elapsed_ms, Ordering::Relaxed);
        self.max_ms.fetch_max(elapsed_ms, Ordering::Relaxed);
    }

    /// （次数、失败次数、最近耗时 ms、最大耗时 ms）
    pub fn snapshot(&self) -> (u64, u64, u64, u64) {
        (
            self.count.load(Ordering::Relaxed),
            self.failed.load(Ordering::Relaxed),
            self.last_ms.load(Ordering::Relaxed),
            self.max_ms.load(Ordering::Relaxed),
        )
    }
}

/// SQLite：管理面查询层的存储。写入失败只计数与告警，不影响转发。
pub struct SqliteSink {
    pool: SqlitePool,
    /// 统计时区偏移（分钟）。启动时来自登记库，重载时由 `/admin/reload` 更新；每条事件写入时读取。
    day_offset_minutes: Arc<AtomicI32>,
    /// 写库次数与耗时指标，和 `/admin/usage-health` 共享。
    metrics: Arc<UsageWriteMetrics>,
}

const DDL: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS usage_events (
        request_id     TEXT PRIMARY KEY,
        ts             TEXT NOT NULL,
        tenant_id      TEXT NOT NULL,
        virtual_key_id TEXT,
        subject_kind   TEXT,
        subject_id     TEXT,
        org_id         TEXT,
        org_kind       TEXT,
        project_id     TEXT,
        project_source TEXT,
        application_id TEXT,
        application_source TEXT,
        tool_id        TEXT,
        tool_source    TEXT,
        provider       TEXT,
        model          TEXT,
        endpoint_id    TEXT,
        status_code    INTEGER,
        tokens_in      INTEGER,
        tokens_out     INTEGER,
        cached_tokens  INTEGER,
        usage_state    TEXT,
        latency_ms     INTEGER,
        ttft_ms        INTEGER,
        user_id        TEXT,
        team_id        TEXT,
        agent_id       TEXT,
        mcp_tool_calls INTEGER,
        mcp_rounds     INTEGER,
        upstream_attempts INTEGER,
        circuit_probe  TEXT,
        key_type       TEXT,
        key_project_id TEXT
    )",
    "CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts)",
    "CREATE INDEX IF NOT EXISTS idx_usage_status ON usage_events(status_code)",
    "CREATE INDEX IF NOT EXISTS idx_usage_endpoint ON usage_events(endpoint_id)",
    "CREATE TABLE IF NOT EXISTS usage_daily (
        day            TEXT NOT NULL,
        org_id         TEXT NOT NULL,
        org_kind       TEXT NOT NULL,
        project_id     TEXT NOT NULL,
        application_id TEXT NOT NULL,
        virtual_key_id TEXT NOT NULL,
        model          TEXT NOT NULL,
        provider       TEXT NOT NULL,
        endpoint_id    TEXT NOT NULL,
        status_code    INTEGER NOT NULL,
        calls          INTEGER NOT NULL,
        failed         INTEGER NOT NULL,
        rejected       INTEGER NOT NULL,
        tokens_in      INTEGER NOT NULL,
        tokens_out     INTEGER NOT NULL,
        cached_tokens  INTEGER NOT NULL,
        not_captured   INTEGER NOT NULL,
        last_ts        TEXT NOT NULL,
        user_id        TEXT NOT NULL DEFAULT '',
        team_id        TEXT NOT NULL DEFAULT '',
        agent_id       TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, model, provider, endpoint_id, status_code)
    )",
    "CREATE TABLE IF NOT EXISTS usage_meta (\n        key   TEXT PRIMARY KEY,\n        value TEXT NOT NULL\n    )",
    "CREATE TABLE IF NOT EXISTS rejected_requests (\n        id             INTEGER PRIMARY KEY AUTOINCREMENT,\n        ts             TEXT NOT NULL,\n        request_id     TEXT NOT NULL,\n        path           TEXT NOT NULL,\n        status_code    INTEGER NOT NULL,\n        reason         TEXT NOT NULL,\n        key_prefix     TEXT,\n        source_ip      TEXT,\n        client_id      TEXT,\n        detail         TEXT,\n        organization_id TEXT\n    )",
    "CREATE INDEX IF NOT EXISTS idx_rejected_ts ON rejected_requests(ts)",
    "CREATE INDEX IF NOT EXISTS idx_rejected_status ON rejected_requests(status_code)",
    "CREATE TABLE IF NOT EXISTS mcp_tool_calls (\n        request_id TEXT NOT NULL,\n        call_index INTEGER NOT NULL,\n        round INTEGER NOT NULL,\n        server_name TEXT NOT NULL,\n        tool_name TEXT NOT NULL,\n        outcome TEXT NOT NULL,\n        duration_ms INTEGER NOT NULL,\n        PRIMARY KEY (request_id, call_index)\n    )",
    "CREATE TABLE IF NOT EXISTS quota_usage (\n        day            TEXT NOT NULL,\n        org_id         TEXT NOT NULL,\n        project_id     TEXT NOT NULL,\n        virtual_key_id TEXT NOT NULL,\n        requests       INTEGER NOT NULL DEFAULT 0,\n        tokens         INTEGER NOT NULL DEFAULT 0,\n        updated_at     TEXT NOT NULL,\n        PRIMARY KEY (day, org_id, project_id, virtual_key_id)\n    )",
];

const INSERT: &str = "INSERT OR IGNORE INTO usage_events (
    request_id, ts, tenant_id, virtual_key_id, subject_kind, subject_id, org_id, org_kind,
    project_id, project_source, application_id, application_source, tool_id, tool_source,
    provider, model, endpoint_id, status_code, tokens_in, tokens_out, cached_tokens,
    usage_state, latency_ms, ttft_ms, user_id, team_id, agent_id, mcp_tool_calls, mcp_rounds,
    upstream_attempts, circuit_probe, key_type, key_project_id
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)";

const INSERT_MCP_CALL: &str = "INSERT INTO mcp_tool_calls (
    request_id, call_index, round, server_name, tool_name, outcome, duration_ms
) VALUES (?,?,?,?,?,?,?)";

const UPSERT_DAILY: &str = "INSERT INTO usage_daily (
    day, org_id, org_kind, project_id, application_id, virtual_key_id, model, provider, endpoint_id, status_code,
    calls, failed, rejected, tokens_in, tokens_out, cached_tokens, not_captured, last_ts,
    user_id, team_id, agent_id
) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(day, org_id, org_kind, project_id, application_id, virtual_key_id, user_id, team_id, agent_id, model, provider, endpoint_id, status_code)
DO UPDATE SET
    calls = calls + 1,
    failed = failed + excluded.failed,
    rejected = rejected + excluded.rejected,
    tokens_in = tokens_in + excluded.tokens_in,
    tokens_out = tokens_out + excluded.tokens_out,
    cached_tokens = cached_tokens + excluded.cached_tokens,
    not_captured = not_captured + excluded.not_captured,
    last_ts = CASE WHEN excluded.last_ts > last_ts THEN excluded.last_ts ELSE last_ts END";

const UPSERT_QUOTA: &str = "INSERT INTO quota_usage (day, org_id, project_id, virtual_key_id, requests, tokens, updated_at)
 VALUES (?,?,?,?,1,?,?)
 ON CONFLICT(day, org_id, project_id, virtual_key_id)
 DO UPDATE SET requests = requests + 1, tokens = tokens + excluded.tokens, updated_at = excluded.updated_at";

fn as_i64(v: Option<u64>) -> Option<i64> {
    v.map(|x| x as i64)
}

impl SqliteSink {
    #[cfg(test)]
    pub async fn open(path: &Path) -> Result<Self, sqlx::Error> {
        Self::open_with_offset(path, Arc::new(AtomicI32::new(0))).await
    }

    /// 带统计时区偏移打开；偏移通过共享原子值在重载时更新，不用重建 sink。
    #[cfg(test)]
    pub async fn open_with_offset(
        path: &Path,
        day_offset_minutes: Arc<AtomicI32>,
    ) -> Result<Self, sqlx::Error> {
        Self::open_with_offset_metrics(
            path,
            day_offset_minutes,
            Arc::new(UsageWriteMetrics::default()),
        )
        .await
    }

    /// 同 `open_with_offset`，并接入外部共享的写库指标（管理接口读取同一份）。
    pub async fn open_with_offset_metrics(
        path: &Path,
        day_offset_minutes: Arc<AtomicI32>,
        metrics: Arc<UsageWriteMetrics>,
    ) -> Result<Self, sqlx::Error> {
        let options = SqliteConnectOptions::new()
            .filename(path)
            .create_if_missing(true);
        let pool = SqlitePoolOptions::new()
            .max_connections(4)
            .connect_with(options)
            .await?;
        for stmt in DDL.iter().copied() {
            sqlx::query(stmt).execute(&pool).await?;
        }
        let sink = Self {
            pool,
            day_offset_minutes,
            metrics,
        };
        sink.seed_meta_if_safe().await?;
        Ok(sink)
    }

    /// 给 usage_meta 补初始值，只在两种安全情形：
    /// - 全新库（还没有明细事件）：当前偏移就是它生成日汇总用的偏移；
    /// - 偏移为 0：老库的日汇总本来就是按 UTC 生成的。
    ///   非 0 偏移又已有明细时不写——查询层会因偏移不一致失败关闭，等 admin rebuild-usage-daily 重算。
    async fn seed_meta_if_safe(&self) -> Result<(), sqlx::Error> {
        let existing = sqlx::query("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
            .fetch_optional(&self.pool)
            .await?;
        if existing.is_some() {
            return Ok(());
        }
        let offset = self.day_offset_minutes.load(Ordering::Relaxed);
        let events: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM usage_events")
            .fetch_one(&self.pool)
            .await?;
        if events == 0 || offset == 0 {
            let mut tx = self.pool.begin().await?;
            for (key, value) in [
                ("day_offset_minutes", offset.to_string()),
                ("rebuilt_at", crate::time::rfc3339_now()),
            ] {
                sqlx::query("INSERT OR REPLACE INTO usage_meta (key, value) VALUES (?1, ?2)")
                    .bind(key)
                    .bind(value)
                    .execute(&mut *tx)
                    .await?;
            }
            tx.commit().await?;
        }
        Ok(())
    }
}

impl SqliteSink {
    /// 写一条事件（明细 + 日汇总 + 配额计数）。返回是否成功；失败只告警，不影响转发。
    async fn write_fact(&self, fact: &UsageFact) -> bool {
        let mut tx = match self.pool.begin().await {
            Ok(tx) => tx,
            Err(e) => {
                tracing::warn!(error = %e, "usage_sink_write_failed");
                return false;
            }
        };
        let inserted = match sqlx::query(INSERT)
            .bind(&fact.request_id)
            .bind(&fact.ts)
            .bind(&fact.tenant_id)
            .bind(&fact.virtual_key_id)
            .bind(subject_kind(fact.subject_kind))
            .bind(&fact.subject_id)
            .bind(&fact.org_id)
            .bind(org_kind(fact.org_kind))
            .bind(fact.attributions.project.value.as_deref())
            .bind(fact.attributions.project.source.map(|s| s.as_str()))
            .bind(fact.attributions.application.value.as_deref())
            .bind(fact.attributions.application.source.map(|s| s.as_str()))
            .bind(fact.attributions.tool.value.as_deref())
            .bind(fact.attributions.tool.source.map(|s| s.as_str()))
            .bind(fact.provider.as_deref())
            .bind(&fact.model)
            .bind(fact.endpoint_id.as_deref())
            .bind(fact.status_code as i64)
            .bind(as_i64(fact.usage.tokens_in))
            .bind(as_i64(fact.usage.tokens_out))
            .bind(as_i64(fact.usage.cached_tokens))
            .bind(fact.usage_state.as_str())
            .bind(fact.latency_ms as i64)
            .bind(as_i64(fact.ttft_ms))
            .bind(fact.user_id.as_deref())
            .bind(fact.team_id.as_deref())
            .bind(fact.agent_id.as_deref())
            .bind(as_i64(fact.mcp_tool_calls))
            .bind(as_i64(fact.mcp_rounds))
            .bind(fact.upstream_attempts as i64)
            .bind(fact.circuit_probe.map(|probe| probe.as_str()))
            .bind(fact.key_type.as_str())
            .bind(fact.key_project_id.as_deref())
            .execute(&mut *tx)
            .await
        {
            Ok(done) => done,
            Err(e) => {
                tracing::warn!(error = %e, "usage_sink_write_failed");
                let _ = tx.rollback().await;
                return false;
            }
        };
        // #352：调用明细与事件同事务写入；明细写失败整体回滚。
        for detail in &fact.mcp_tool_calls_detail {
            if let Err(e) = sqlx::query(INSERT_MCP_CALL)
                .bind(&fact.request_id)
                .bind(i64::from(detail.call_index))
                .bind(i64::from(detail.round))
                .bind(&detail.server_name)
                .bind(&detail.tool_name)
                .bind(&detail.outcome)
                .bind(detail.duration_ms as i64)
                .execute(&mut *tx)
                .await
            {
                tracing::warn!(error = %e, "usage_sink_write_failed");
                let _ = tx.rollback().await;
                return false;
            }
        }
        // 重复 request_id：明细没新增，日汇总也不能重复累加。
        if inserted.rows_affected() == 0 {
            if let Err(e) = tx.commit().await {
                tracing::warn!(error = %e, "usage_sink_write_failed");
                return false;
            }
            return true;
        }
        let day = crate::usage_time::reporting_day(
            &fact.ts,
            self.day_offset_minutes.load(Ordering::Relaxed),
        );
        let failed: i64 = i64::from(fact.status_code >= 500);
        let rejected: i64 = i64::from(matches!(fact.status_code, 401 | 429));
        let not_captured: i64 = i64::from(matches!(fact.usage_state, UsageState::NotCaptured));
        let result = sqlx::query(UPSERT_DAILY)
            .bind(&day)
            .bind(&fact.org_id)
            .bind(org_kind(fact.org_kind))
            .bind(fact.attributions.project.value.as_deref().unwrap_or(""))
            .bind(fact.attributions.application.value.as_deref().unwrap_or(""))
            .bind(&fact.virtual_key_id)
            .bind(&fact.model)
            .bind(fact.provider.as_deref().unwrap_or(""))
            .bind(fact.endpoint_id.as_deref().unwrap_or(""))
            .bind(fact.status_code as i64)
            .bind(failed)
            .bind(rejected)
            .bind(as_i64(fact.usage.tokens_in).unwrap_or(0))
            .bind(as_i64(fact.usage.tokens_out).unwrap_or(0))
            .bind(as_i64(fact.usage.cached_tokens).unwrap_or(0))
            .bind(not_captured)
            .bind(&fact.ts)
            .bind(fact.user_id.as_deref().unwrap_or(""))
            .bind(fact.team_id.as_deref().unwrap_or(""))
            .bind(fact.agent_id.as_deref().unwrap_or(""))
            .execute(&mut *tx)
            .await;
        if result.is_ok() {
            let tokens = as_i64(fact.usage.tokens_in).unwrap_or(0)
                + as_i64(fact.usage.tokens_out).unwrap_or(0);
            let quota = sqlx::query(UPSERT_QUOTA)
                .bind(day)
                .bind(&fact.org_id)
                .bind(fact.attributions.project.value.as_deref().unwrap_or(""))
                .bind(&fact.virtual_key_id)
                .bind(tokens)
                .bind(&fact.ts)
                .execute(&mut *tx)
                .await;
            if let Err(e) = quota {
                tracing::warn!(error = %e, "quota_usage_write_failed");
            }
        }
        match result {
            Ok(_) => {
                if let Err(e) = tx.commit().await {
                    tracing::warn!(error = %e, "usage_sink_write_failed");
                    return false;
                }
                true
            }
            Err(e) => {
                tracing::warn!(error = %e, "usage_sink_write_failed");
                let _ = tx.rollback().await;
                false
            }
        }
    }
}

impl UsageSink for SqliteSink {
    fn record<'a>(&'a self, fact: &'a UsageFact) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>> {
        Box::pin(async move {
            let started = Instant::now();
            let ok = self.write_fact(fact).await;
            self.metrics
                .observe(started.elapsed().as_millis() as u64, ok);
        })
    }
}

/// 双写：日志 + 某个存储。失败互不影响。
pub struct TeeSink {
    a: Arc<dyn UsageSink>,
    b: Arc<dyn UsageSink>,
}

impl TeeSink {
    pub fn new(a: Arc<dyn UsageSink>, b: Arc<dyn UsageSink>) -> Self {
        Self { a, b }
    }
}

impl UsageSink for TeeSink {
    fn record<'a>(&'a self, fact: &'a UsageFact) -> Pin<Box<dyn Future<Output = ()> + Send + 'a>> {
        Box::pin(async move {
            self.a.record(fact).await;
            self.b.record(fact).await;
        })
    }
}

/// 被拒请求（M9.3）的落库端：只写 rejected_requests，不参与转发。
///
/// 与用量 sink 共用同一个用量库文件；用量 sink 是 log 模式时没有库可写，由装配点留 None。
pub struct RejectedSink {
    pool: SqlitePool,
}

impl RejectedSink {
    pub async fn open(path: &Path) -> Result<Self, sqlx::Error> {
        let options = SqliteConnectOptions::new()
            .filename(path)
            .create_if_missing(true);
        let pool = SqlitePoolOptions::new()
            .max_connections(2)
            .connect_with(options)
            .await?;
        for stmt in DDL
            .iter()
            .copied()
            .filter(|stmt| stmt.contains("rejected_requests") || stmt.contains("idx_rejected"))
        {
            sqlx::query(stmt).execute(&pool).await?;
        }
        // 旧表兼容：建表语句是 IF NOT EXISTS，老库已有表不会自动长出组织归属列。
        // 缺列就补上（与 migrate 用量库 v7 同一形状），保证 INSERT 不会因缺列失败。
        let columns = crate::schema::table_columns(&pool, "rejected_requests").await;
        if !columns.iter().any(|name| name == "organization_id") {
            sqlx::query("ALTER TABLE rejected_requests ADD COLUMN organization_id TEXT")
                .execute(&pool)
                .await?;
        }
        Ok(Self { pool })
    }

    /// 写一条被拒记录；失败只告警，不影响拒绝响应本身。
    pub async fn record(&self, entry: &RejectedEntry<'_>) {
        let result = sqlx::query(
            "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, key_prefix, source_ip, client_id, detail, organization_id) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
        )
        .bind(entry.ts)
        .bind(entry.request_id)
        .bind(entry.path)
        .bind(entry.status_code as i64)
        .bind(entry.reason)
        .bind(entry.key_prefix)
        .bind(entry.source_ip)
        .bind(entry.client_id)
        .bind(entry.detail)
        .bind(entry.organization_id)
        .execute(&self.pool)
        .await;
        if let Err(e) = result {
            tracing::warn!(error = %e, "rejected_request_write_failed");
        }
    }
}

/// 一条被拒请求（M9.3）：只有取证必需的字段，没有请求体与明文密钥。
pub struct RejectedEntry<'a> {
    pub ts: &'a str,
    pub request_id: &'a str,
    pub path: &'a str,
    pub status_code: u16,
    pub reason: &'a str,
    pub key_prefix: Option<&'a str>,
    pub source_ip: Option<&'a str>,
    pub client_id: Option<&'a str>,
    pub detail: Option<&'a str>,
    /// 已解析出身份时的组织归属；401 无身份为 None。
    pub organization_id: Option<&'a str>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::identity::{KeyType, OrgKind, SubjectKind};
    use crate::usage::{Attribution, AttributionSource, Attributions, TokenUsage};
    use sqlx::Row;

    fn test_path() -> std::path::PathBuf {
        let dir =
            std::env::temp_dir().join(format!("usage-sink-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).expect("建临时目录");
        dir.join("usage.db")
    }

    fn fact(
        request_id: &str,
        ts: &str,
        org_id: &str,
        model: &str,
        status_code: u16,
        tokens: Option<(u64, u64)>,
        usage_state: UsageState,
    ) -> UsageFact {
        UsageFact {
            ts: ts.into(),
            request_id: request_id.into(),
            tenant_id: "t1".into(),
            virtual_key_id: "k1".into(),
            subject_kind: SubjectKind::Person,
            subject_id: "s1".into(),
            org_id: org_id.into(),
            org_kind: OrgKind::Internal,
            user_id: Some("s1".into()),
            team_id: None,
            agent_id: None,
            key_type: KeyType::Personal,
            key_project_id: Some("proj-1".into()),
            attributions: Attributions {
                project: Attribution {
                    value: Some("proj-1".into()),
                    source: Some(AttributionSource::Key),
                },
                application: Attribution::default(),
                tool: Attribution::default(),
            },
            provider: Some("deepseek".into()),
            endpoint_id: Some("ep-1".into()),
            model: model.into(),
            usage: TokenUsage {
                tokens_in: tokens.map(|(i, _)| i),
                tokens_out: tokens.map(|(_, o)| o),
                cached_tokens: tokens.map(|_| 2),
            },
            usage_state,
            latency_ms: 100,
            ttft_ms: Some(20),
            status_code,
            upstream_attempts: 1,
            circuit_probe: None,
            mcp_tool_calls: None,
            mcp_rounds: None,
            mcp_tool_calls_detail: Vec::new(),
        }
    }

    async fn rows(path: &std::path::Path) -> Vec<sqlx::sqlite::SqliteRow> {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(path))
            .await
            .expect("打开查看");
        let rows = sqlx::query("SELECT * FROM usage_daily ORDER BY day, model, status_code")
            .fetch_all(&pool)
            .await
            .expect("读 usage_daily");
        pool.close().await;
        rows
    }

    #[test]
    fn write_metrics_tracks_count_failures_and_max() {
        let metrics = UsageWriteMetrics::default();
        metrics.observe(5, true);
        metrics.observe(12, false);
        metrics.observe(3, true);
        assert_eq!(metrics.snapshot(), (3, 1, 3, 12));
    }

    #[tokio::test]
    async fn sink_records_write_metrics_for_each_event() {
        let path = test_path();
        let metrics = Arc::new(UsageWriteMetrics::default());
        let sink = SqliteSink::open_with_offset_metrics(
            &path,
            Arc::new(AtomicI32::new(0)),
            metrics.clone(),
        )
        .await
        .expect("打开 sink");
        sink.record(&fact(
            "m1",
            "2026-12-15T08:00:00Z",
            "org-a",
            "m-alpha",
            200,
            Some((1, 1)),
            UsageState::Captured,
        ))
        .await;
        let (count, failed, last_ms, max_ms) = metrics.snapshot();
        assert_eq!(count, 1);
        assert_eq!(failed, 0);
        assert!(last_ms <= max_ms, "max 不应小于最近耗时");
    }

    #[tokio::test]
    async fn sink_aggregates_new_events_and_ignores_duplicate_request() {
        let path = test_path();
        let sink = SqliteSink::open(&path).await.expect("打开 sink");
        let ok = fact(
            "r1",
            "2026-12-15T08:00:00Z",
            "org-a",
            "m-alpha",
            200,
            Some((10, 5)),
            UsageState::Captured,
        );
        sink.record(&ok).await;
        // 同一个 request_id 回放：明细不新增，日汇总也不累加。
        sink.record(&ok).await;
        // 同桶第二条：计数与令牌累加。
        sink.record(&fact(
            "r2",
            "2026-12-15T09:00:00Z",
            "org-a",
            "m-alpha",
            500,
            Some((7, 3)),
            UsageState::Captured,
        ))
        .await;
        // 未采集用量：令牌按 0，not_captured 计数。
        sink.record(&fact(
            "r3",
            "2026-12-15T10:00:00Z",
            "org-a",
            "m-alpha",
            401,
            None,
            UsageState::NotCaptured,
        ))
        .await;
        // 跨天 / 不同模型：独立桶。
        sink.record(&fact(
            "r4",
            "2026-12-16T00:00:01Z",
            "org-b",
            "m-beta",
            429,
            Some((1, 2)),
            UsageState::Captured,
        ))
        .await;

        let daily = rows(&path).await;
        assert_eq!(
            daily.len(),
            4,
            "同桶同状态码合并；跨状态 / 跨天 / 换模型分行"
        );
        let ok_row = daily
            .iter()
            .find(|r| {
                r.get::<String, _>("day") == "2026-12-15" && r.get::<i64, _>("status_code") == 200
            })
            .expect("200 桶");
        assert_eq!(ok_row.get::<String, _>("model"), "m-alpha");
        assert_eq!(
            ok_row.get::<i64, _>("calls"),
            1,
            "r1 重复只算一次，r2 是 500 另起一行"
        );
        assert_eq!(ok_row.get::<i64, _>("failed"), 0);
        assert_eq!(ok_row.get::<i64, _>("rejected"), 0);
        assert_eq!(ok_row.get::<i64, _>("tokens_in"), 10);
        assert_eq!(ok_row.get::<i64, _>("tokens_out"), 5);
        assert_eq!(ok_row.get::<i64, _>("cached_tokens"), 2);
        assert_eq!(ok_row.get::<i64, _>("not_captured"), 0);
        assert_eq!(ok_row.get::<String, _>("last_ts"), "2026-12-15T08:00:00Z");
        let failed_row = daily
            .iter()
            .find(|r| r.get::<i64, _>("status_code") == 500)
            .expect("500 桶");
        assert_eq!(failed_row.get::<i64, _>("calls"), 1);
        assert_eq!(failed_row.get::<i64, _>("failed"), 1);
        assert_eq!(failed_row.get::<i64, _>("tokens_in"), 7);
        let rejected_row = daily
            .iter()
            .find(|r| r.get::<i64, _>("status_code") == 401)
            .expect("401 桶");
        assert_eq!(rejected_row.get::<i64, _>("calls"), 1);
        assert_eq!(rejected_row.get::<i64, _>("rejected"), 1);
        assert_eq!(rejected_row.get::<i64, _>("not_captured"), 1);
        assert_eq!(rejected_row.get::<i64, _>("tokens_in"), 0);
        assert_eq!(
            rejected_row.get::<String, _>("last_ts"),
            "2026-12-15T10:00:00Z"
        );
        let next_day = daily
            .iter()
            .find(|r| r.get::<String, _>("day") == "2026-12-16")
            .expect("跨天桶");
        assert_eq!(next_day.get::<String, _>("org_id"), "org-b");
        assert_eq!(next_day.get::<String, _>("model"), "m-beta");
        assert_eq!(next_day.get::<i64, _>("rejected"), 1);

        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(&path))
            .await
            .expect("打开查看");
        let events: i64 = sqlx::query("SELECT COUNT(*) AS n FROM usage_events")
            .fetch_one(&pool)
            .await
            .expect("读事件")
            .get("n");
        assert_eq!(events, 4, "重复 request_id 只落一条明细");
        let failed: i64 = sqlx::query("SELECT SUM(failed) AS n FROM usage_daily")
            .fetch_one(&pool)
            .await
            .expect("读汇总")
            .get("n");
        assert_eq!(failed, 1);
        let rejected: i64 = sqlx::query("SELECT SUM(rejected) AS n FROM usage_daily")
            .fetch_one(&pool)
            .await
            .expect("读汇总")
            .get("n");
        assert_eq!(rejected, 2, "401 与 429 各算一次被拒");
        pool.close().await;
        let _ = std::fs::remove_dir_all(path.parent().expect("临时目录"));
    }

    #[tokio::test]
    async fn sink_uses_configured_day_offset_and_seeds_meta() {
        let path = test_path();
        let offset = Arc::new(AtomicI32::new(480));
        let sink = SqliteSink::open_with_offset(&path, offset.clone())
            .await
            .expect("打开 sink");
        sink.record(&fact(
            "r-off",
            "2026-12-14T16:00:00Z",
            "org-a",
            "m-alpha",
            200,
            Some((1, 1)),
            UsageState::Captured,
        ))
        .await;
        let first_rows = rows(&path).await;
        assert_eq!(first_rows[0].get::<String, _>("day"), "2026-12-15");

        // 全新库打开时把当前偏移记进 usage_meta，查询层不会误判成「待重算」。
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(&path))
            .await
            .expect("打开查看");
        let meta: String =
            sqlx::query_scalar("SELECT value FROM usage_meta WHERE key = 'day_offset_minutes'")
                .fetch_one(&pool)
                .await
                .expect("读 meta");
        assert_eq!(meta, "480");
        pool.close().await;

        // 重载改偏移后，新事件按新偏移归日（旧日汇总行不自动搬）。
        offset.store(-300, Ordering::Relaxed);
        sink.record(&fact(
            "r-off-2",
            "2026-12-15T02:00:00Z",
            "org-a",
            "m-alpha",
            200,
            Some((1, 1)),
            UsageState::Captured,
        ))
        .await;
        let next_rows = rows(&path).await;
        assert!(next_rows
            .iter()
            .any(|row| row.get::<String, _>("day") == "2026-12-14"));
        let _ = std::fs::remove_dir_all(path.parent().expect("临时目录"));
    }

    #[tokio::test]
    async fn sink_writes_and_aggregates_team_user_and_agent_dimensions() {
        let path = test_path();
        let sink = SqliteSink::open(&path).await.expect("打开 sink");
        let mut first = fact(
            "r-dim-1",
            "2026-12-15T08:00:00Z",
            "org-a",
            "m-alpha",
            200,
            Some((10, 5)),
            UsageState::Captured,
        );
        first.user_id = Some("u1".into());
        first.team_id = Some("tm1".into());
        first.agent_id = None;
        sink.record(&first).await;

        // 同一 key / 模型，但用户与团队不同：应落到独立日汇总桶。
        let mut second = first.clone();
        second.request_id = "r-dim-2".into();
        second.user_id = Some("u2".into());
        second.team_id = Some("tm2".into());
        sink.record(&second).await;

        // 团队密钥（无用户）与 Agent 密钥。
        let mut team_key = first.clone();
        team_key.request_id = "r-dim-3".into();
        team_key.user_id = None;
        team_key.team_id = Some("tm1".into());
        sink.record(&team_key).await;
        let mut agent_key = first.clone();
        agent_key.request_id = "r-dim-4".into();
        agent_key.user_id = None;
        agent_key.team_id = None;
        agent_key.agent_id = Some("a1".into());
        sink.record(&agent_key).await;

        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(&path))
            .await
            .expect("打开查看");
        type EventDimsRow = (String, Option<String>, Option<String>, Option<String>);
        let events: Vec<EventDimsRow> = sqlx::query_as(
            "SELECT request_id, user_id, team_id, agent_id FROM usage_events ORDER BY request_id",
        )
        .fetch_all(&pool)
        .await
        .expect("读事件");
        assert_eq!(
            events,
            vec![
                (
                    "r-dim-1".to_string(),
                    Some("u1".to_string()),
                    Some("tm1".to_string()),
                    None
                ),
                (
                    "r-dim-2".to_string(),
                    Some("u2".to_string()),
                    Some("tm2".to_string()),
                    None
                ),
                ("r-dim-3".to_string(), None, Some("tm1".to_string()), None),
                ("r-dim-4".to_string(), None, None, Some("a1".to_string())),
            ]
        );
        let daily = rows(&path).await;
        assert_eq!(daily.len(), 4, "新维度应分到不同日汇总桶");
        let user_row = daily
            .iter()
            .find(|row| row.get::<String, _>("user_id") == "u1")
            .expect("u1 桶");
        assert_eq!(user_row.get::<String, _>("team_id"), "tm1");
        let agent_row = daily
            .iter()
            .find(|row| row.get::<String, _>("agent_id") == "a1")
            .expect("a1 桶");
        assert_eq!(agent_row.get::<String, _>("user_id"), "");
        pool.close().await;
        let _ = std::fs::remove_dir_all(path.parent().expect("临时目录"));
    }

    #[tokio::test]
    async fn rejected_sink_records_organization_id_when_present_and_null_when_absent() {
        let path = test_path();
        let sink = RejectedSink::open(&path).await.expect("打开被拒 sink");
        for (request_id, organization_id) in [("rej-1", Some("org-a")), ("rej-2", None)] {
            sink.record(&RejectedEntry {
                ts: "2026-12-24T00:00:00Z",
                request_id,
                path: "/v1/messages",
                status_code: 429,
                reason: "quota_exceeded",
                key_prefix: Some("agw-t1-1234…"),
                source_ip: Some("127.0.0.1"),
                client_id: Some("test-client"),
                detail: Some("quota exceeded"),
                organization_id,
            })
            .await;
        }
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(&path))
            .await
            .expect("打开查看");
        let rows: Vec<(String, Option<String>)> = sqlx::query_as(
            "SELECT request_id, organization_id FROM rejected_requests ORDER BY request_id",
        )
        .fetch_all(&pool)
        .await
        .expect("读被拒记录");
        assert_eq!(
            rows,
            vec![
                ("rej-1".to_string(), Some("org-a".to_string())),
                ("rej-2".to_string(), None),
            ]
        );
        pool.close().await;
        let _ = std::fs::remove_dir_all(path.parent().expect("临时目录"));
    }

    #[tokio::test]
    async fn rejected_sink_upgrades_an_old_table_without_organization_id() {
        let path = test_path();
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(
                SqliteConnectOptions::new()
                    .filename(&path)
                    .create_if_missing(true),
            )
            .await
            .expect("建旧库");
        sqlx::query(
            "CREATE TABLE rejected_requests (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                ts             TEXT NOT NULL,
                request_id     TEXT NOT NULL,
                path           TEXT NOT NULL,
                status_code    INTEGER NOT NULL,
                reason         TEXT NOT NULL,
                key_prefix     TEXT,
                source_ip      TEXT,
                client_id      TEXT,
                detail         TEXT
            )",
        )
        .execute(&pool)
        .await
        .expect("旧表 DDL");
        sqlx::query(
            "INSERT INTO rejected_requests (ts, request_id, path, status_code, reason, detail) VALUES ('2026-12-01T00:00:00Z', 'old', '/v1/messages', 401, 'unknown_key', NULL)",
        )
        .execute(&pool)
        .await
        .expect("旧行");
        pool.close().await;

        let sink = RejectedSink::open(&path).await.expect("旧表应能补列打开");
        sink.record(&RejectedEntry {
            ts: "2026-12-24T00:00:00Z",
            request_id: "new",
            path: "/v1/messages",
            status_code: 429,
            reason: "quota_exceeded",
            key_prefix: None,
            source_ip: None,
            client_id: None,
            detail: None,
            organization_id: Some("org-b"),
        })
        .await;

        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(SqliteConnectOptions::new().filename(&path))
            .await
            .expect("打开查看");
        let rows: Vec<(String, Option<String>)> =
            sqlx::query_as("SELECT request_id, organization_id FROM rejected_requests ORDER BY id")
                .fetch_all(&pool)
                .await
                .expect("读被拒记录");
        assert_eq!(
            rows,
            vec![
                ("old".to_string(), None),
                ("new".to_string(), Some("org-b".to_string())),
            ],
            "旧表自动补列，旧行保持空，新行写入组织"
        );
        pool.close().await;
        let _ = std::fs::remove_dir_all(path.parent().expect("临时目录"));
    }
}
