import { useCallback, useEffect, useRef, useState } from "react";
import { RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { fetchUsageEventByRequest, type PlaygroundUsageEvent } from "@/lib/playground";
import {
  costEstimateText,
  rejectionReasonText,
  type PlaygroundCostEstimate,
  type PlaygroundRejectedRecord,
} from "@/lib/playgroundTrace";

const RETRY_DELAYS_MS = [600, 900, 1200, 1500, 2000];

const FIELDS: { key: string; label: string }[] = [
  { key: "ts", label: "时间" },
  { key: "status_code", label: "状态码" },
  { key: "model", label: "模型" },
  { key: "endpoint_id", label: "接入点" },
  { key: "tokens_in", label: "输入令牌" },
  { key: "tokens_out", label: "输出令牌" },
  { key: "cached_tokens", label: "缓存命中" },
  { key: "usage_state", label: "计量状态" },
  { key: "latency_ms", label: "总耗时(ms)" },
  { key: "ttft_ms", label: "首字耗时(ms)" },
  { key: "org_id", label: "组织" },
  { key: "project_id", label: "项目" },
  { key: "virtual_key_id", label: "虚拟密钥" },
];

function display(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}

/** 用量事件追踪卡：拿响应头 x-request-id 查用量库，事件异步落库，查不到自动重试几次。 */
export function PlaygroundTrace({
  requestId,
  testIdPrefix = "playground",
}: {
  requestId: string | null;
  testIdPrefix?: string;
}) {
  const [event, setEvent] = useState<PlaygroundUsageEvent | null>(null);
  const [rejected, setRejected] = useState<PlaygroundRejectedRecord | null>(null);
  const [estimatedCost, setEstimatedCost] = useState<PlaygroundCostEstimate | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const runRef = useRef(0);

  const load = useCallback(
    async (id: string, autoRetry: boolean) => {
      const token = ++runRef.current;
      setEvent(null);
      setRejected(null);
      setEstimatedCost(null);
      setError(null);
      setLoading(true);
      setRetrying(autoRetry);
      const attempts = autoRetry ? RETRY_DELAYS_MS.length + 1 : 1;
      try {
        for (let attempt = 0; attempt < attempts; attempt++) {
          if (runRef.current !== token) return;
          const result = await fetchUsageEventByRequest(id);
          if (runRef.current !== token) return;
          if (result.event || result.rejected) {
            setEvent(result.event);
            setRejected(result.rejected);
            setEstimatedCost(result.estimated_cost);
            setError(null);
            return;
          }
          setEvent(null);
          setRejected(null);
          setEstimatedCost(null);
          if (attempt < attempts - 1) {
            await new Promise((resolve) => setTimeout(resolve, RETRY_DELAYS_MS[attempt]));
          }
        }
      } catch (err) {
        if (runRef.current === token) setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (runRef.current === token) {
          setLoading(false);
          setRetrying(false);
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (requestId) void load(requestId, true);
    return () => {
      runRef.current += 1;
    };
  }, [requestId, load]);

  return (
    <section className="space-y-3" data-testid={`${testIdPrefix}-trace`}>
      <div className="mb-3 flex items-center gap-2">
        <h2 className="text-[length:var(--text-section-title)] font-semibold">请求追踪</h2>
        {requestId ? (
          <code className="truncate rounded-tag bg-foreground/5 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)]" data-testid={`${testIdPrefix}-request-id`}>
            {requestId}
          </code>
        ) : (
          <span className="text-[length:var(--text-caption)] text-faint">发送后显示 request_id</span>
        )}
        {requestId ? (
          <Button
            variant="ghost"
            size="xs"
            className="ml-auto"
            onClick={() => void load(requestId, false)}
            disabled={loading}
            data-testid={`${testIdPrefix}-trace-refresh`}
          >
            <RefreshCw className="mr-1 size-3" /> 查询
          </Button>
        ) : null}
      </div>
      {!requestId ? (
        <p className="text-[length:var(--text-section-title)] text-muted-foreground">
          每次发送都会生成 x-request-id，这里按它查用量事件（归属、模型、令牌、耗时）。
        </p>
      ) : error ? (
        <p className="text-[length:var(--text-section-title)] text-destructive" data-testid={`${testIdPrefix}-trace-error`}>
          查询失败：{error}
        </p>
      ) : rejected || event ? (
        <div className="space-y-3">
          {rejected ? (
            <div
              className="space-y-2 rounded-lg border border-warn/30 bg-warn/5 px-3 py-2.5"
              data-testid={`${testIdPrefix}-trace-rejected`}
            >
              <div className="text-[length:var(--text-table)] font-semibold text-warn">
                请求被拒 · HTTP {rejected.status_code}
              </div>
              <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1.5 text-[length:var(--text-section-title)]">
                <dt className="text-muted-foreground">原因</dt>
                <dd className="min-w-0 break-all" data-testid={`${testIdPrefix}-trace-rejected-reason`}>
                  {rejectionReasonText(rejected.reason)}
                </dd>
                <dt className="text-muted-foreground">路径</dt>
                <dd className="min-w-0 break-all font-mono">{display(rejected.path)}</dd>
                {rejected.detail ? (
                  <>
                    <dt className="text-muted-foreground">明细</dt>
                    <dd className="min-w-0 break-all font-mono">{rejected.detail}</dd>
                  </>
                ) : null}
                {rejected.key_prefix ? (
                  <>
                    <dt className="text-muted-foreground">密钥前缀</dt>
                    <dd className="min-w-0 break-all font-mono">{rejected.key_prefix}</dd>
                  </>
                ) : null}
                <dt className="text-muted-foreground">时间</dt>
                <dd className="min-w-0 break-all font-mono">{display(rejected.ts)}</dd>
              </dl>
            </div>
          ) : null}
          {event ? (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1.5 text-[length:var(--text-section-title)]" data-testid={`${testIdPrefix}-trace-event`}>
              {FIELDS.map((field) => (
                <div key={field.key} className="contents">
                  <dt className="text-muted-foreground">{field.label}</dt>
                  <dd className="min-w-0 break-all font-mono">{display(event[field.key])}</dd>
                </div>
              ))}
            </dl>
          ) : null}
          {event ? (
            <p
              className="border-t border-border/50 pt-2 text-[length:var(--text-section-title)] text-ink-2"
              data-testid={`${testIdPrefix}-trace-cost`}
            >
              {costEstimateText(estimatedCost)}
            </p>
          ) : null}
        </div>
      ) : loading ? (
        <p className="text-[length:var(--text-section-title)] text-muted-foreground" data-testid={`${testIdPrefix}-trace-pending`}>
          {retrying ? "用量事件还在落库，自动重试中…" : "查询中…"}
        </p>
      ) : (
        <p className="text-[length:var(--text-section-title)] text-muted-foreground" data-testid={`${testIdPrefix}-trace-empty`}>
          用量库里暂时没有这条 request_id 的事件（用量写入可能延迟或未开启）。可点「查询」重试。
        </p>
      )}
    </section>
  );
}
