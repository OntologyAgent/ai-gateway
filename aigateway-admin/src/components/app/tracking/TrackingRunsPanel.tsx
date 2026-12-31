import { Loader2, Play } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { runItemStatusLabel, runStatusLabel, triggerLabel, type TrackingRun } from "@/lib/tracking";
import { utcStampOrDash as formatTime } from "@/lib/time";

function ItemPill({ status }: { status: string }) {
  const tone =
    status === "changed"
      ? "bg-primary/10 text-primary"
      : status === "failed"
        ? "bg-warn/12 text-warn"
        : status === "baseline"
          ? "bg-ok/10 text-ok"
          : "bg-foreground/6 text-faint";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{runItemStatusLabel(status)}</span>;
}

function RunPill({ status }: { status: string }) {
  const tone =
    status === "completed" ? "bg-ok/10 text-ok" : status === "failed" ? "bg-warn/12 text-warn" : "bg-primary/10 text-primary";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{runStatusLabel(status)}</span>;
}

/** 上游跟踪页「运行记录」标签面板：手动触发入口、运行卡片与单源结果表。 */
export function TrackingRunsPanel({
  runs,
  runsError,
  loading,
  canWrite,
  running,
  retryingKey,
  onTriggerRun,
  onRetryItem,
}: {
  runs: TrackingRun[];
  runsError: string | null;
  loading: boolean;
  canWrite: boolean;
  running: boolean;
  retryingKey?: string | null;
  onTriggerRun: () => void;
  onRetryItem: (providerId: string, sourceId: string) => void;
}) {
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-3">
        <p className="text-[length:var(--text-table)] text-muted-foreground">
          每次运行记录来源总数、变化数、失败数与单源结果；连续三次失败或结构解析失败会记录告警事件。
        </p>
        {canWrite ? (
          <Button className="ml-auto h-8 bg-primary" onClick={onTriggerRun} disabled={running}>
            {running ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <Play className="mr-1.5 size-3.5" />}
            手动触发运行
          </Button>
        ) : null}
      </div>
      {runsError ? (
        <div className="glass rounded-card">
          <TableState kind="error" title={`运行记录读取失败：${runsError}`} compact />
        </div>
      ) : runs.length === 0 ? (
        <div className="glass rounded-card">
          {loading ? (
            <TableState kind="loading" title="读取运行记录…" compact />
          ) : (
            <TableState kind="empty" title="还没有运行记录；点击「手动触发运行」开始首次抓取（首次建立基线，不生成提案）。" compact />
          )}
        </div>
      ) : (
        runs.map((run) => (
          <div key={run.run_id} className="glass overflow-hidden rounded-card">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-b border-border px-4.5 py-3">
              <span className="font-mono text-[length:var(--text-mono)] text-ink-2">{run.run_id}</span>
              <RunPill status={run.status} />
              <span className="text-[length:var(--text-table)] text-faint">
                {triggerLabel(run.trigger)}{run.triggered_by ? " · " + run.triggered_by : ""} · 开始 {formatTime(run.started_at)}
                {run.finished_at ? " · 结束 " + formatTime(run.finished_at) : ""}
              </span>
              <span className="ml-auto text-[length:var(--text-table)] text-faint">
                接入方 {run.provider_count} · 来源 {run.source_count} · 变化 {run.changed_count} · 失败 {run.failed_count}
                {run.analysis_mode ? " · 分析 " + run.analysis_mode : ""}
              </span>
            </div>
            {run.error_summary ? (
              <div className="border-b border-border bg-warn/6 px-4.5 py-2 text-[length:var(--text-table)] text-warn">{run.error_summary}</div>
            ) : null}
            {run.items.length === 0 ? (
              <div className="px-4.5 py-4 text-[length:var(--text-section-title)] text-muted-foreground">本次运行没有抓取来源（没有选用的接入方或启用来源）。</div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-8 px-4.5">接入方 / 来源</TableHead>
                    <TableHead className="h-8">结果</TableHead>
                    <TableHead className="h-8">HTTP</TableHead>
                    <TableHead className="h-8">快照</TableHead>
                    <TableHead className="h-8">失败原因 / 错误</TableHead>
                    <TableHead className="h-8 pr-4.5 text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {run.items.map((item) => (
                    <TableRow key={run.run_id + "|" + item.provider_id + "|" + item.source_id} className="border-border/50">
                      <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-mono)]">{item.provider_id} / {item.source_id}</TableCell>
                      <TableCell><ItemPill status={item.status} /></TableCell>
                      <TableCell className="font-mono text-[length:var(--text-mono)] text-faint">{item.http_status ?? "—"}</TableCell>
                      <TableCell className="font-mono text-[length:var(--text-mono)] text-faint">{item.snapshot_id ? "#" + item.snapshot_id : "—"}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-warn">{item.error || "—"}</TableCell>
                      <TableCell className="pr-4.5 text-right">
                        {canWrite && item.status === "failed" ? (
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
                            disabled={retryingKey === item.provider_id + "/" + item.source_id}
                            onClick={() => onRetryItem(item.provider_id, item.source_id)}
                          >
                            {retryingKey === item.provider_id + "/" + item.source_id ? (
                              <Loader2 animated={false} className="mr-1 size-3 animate-spin" />
                            ) : null}
                            重试
                          </Button>
                        ) : (
                          <span className="text-[length:var(--text-table)] text-faint">—</span>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>
        ))
      )}
    </div>
  );
}
