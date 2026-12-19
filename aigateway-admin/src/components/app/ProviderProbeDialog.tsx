import { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { probeEndpoint, probeVerdict, type Endpoint, type ProbeResult } from "@/lib/endpoints";
import { cn } from "@/lib/utils";

type Row = { endpoint: Endpoint; state: "wait" | "running" | "done" | "failed"; result?: ProbeResult; detail?: string };

/** 测一台接入方名下的全部线路（设计 2.6 / B3）：逐条串行、带进度，结束出一张汇总表。
 *  串行是刻意的——并发打上游容易被限速，结论反而不可信。只回答能不能到达，不写熔断状态。 */
export function ProviderProbeDialog({
  open,
  onOpenChange,
  title,
  endpoints,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  endpoints: Endpoint[];
}) {
  const [rows, setRows] = useState<Row[]>([]);
  const [running, setRunning] = useState(false);
  /** 默认非流式（快、便宜，只看通不通与响应时间）；流式是 200 字自我介绍，带回首字 / 总耗时 / token 数 / 速度。 */
  const [stream, setStream] = useState(false);

  useEffect(() => {
    if (!open) return;
    setRows(endpoints.map((endpoint) => ({ endpoint, state: "wait" })));
    setRunning(false);
  }, [open, endpoints]);

  /** 换测法：已出的结果作废，重新摆好等下一次开始。 */
  const switchMode = (next: boolean) => {
    if (running || next === stream) return;
    setStream(next);
    setRows(endpoints.map((endpoint) => ({ endpoint, state: "wait" })));
  };

  const start = async () => {
    setRunning(true);
    setRows(endpoints.map((endpoint) => ({ endpoint, state: "wait" })));
    for (const endpoint of endpoints) {
      setRows((prev) => prev.map((row) => (row.endpoint.id === endpoint.id ? { ...row, state: "running" } : row)));
      try {
        const result = await probeEndpoint(endpoint.id, stream);
        setRows((prev) => prev.map((row) => (row.endpoint.id === endpoint.id ? { ...row, state: "done", result } : row)));
      } catch (e) {
        setRows((prev) =>
          prev.map((row) =>
            row.endpoint.id === endpoint.id ? { ...row, state: "failed", detail: e instanceof Error ? e.message : "测试失败" } : row,
          ),
        );
      }
    }
    setRunning(false);
  };

  const finished = rows.filter((row) => row.state === "done" || row.state === "failed").length;
  const ok = rows.filter((row) => row.state === "done" && row.result && probeVerdict(row.result).tone === "ok").length;
  const warn = rows.filter((row) => row.state === "done" && row.result && probeVerdict(row.result).tone === "warn").length;
  const bad = rows.filter((row) => row.state === "failed" || (row.state === "done" && row.result && probeVerdict(row.result).tone === "bad")).length;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[620px] rounded-card border-border sm:max-w-[620px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">{title}</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            {stream
              ? "逐条让上游写一段约 200 字的自我介绍，量首字时间、总耗时、输出 token 数与每秒 token 数；"
              : "逐条发一句 hi 的最小请求，只看通不通与响应时间；"}
            {endpoints.length} 条线路，串行跑完就出结果。
          </DialogDescription>
          {/* 两种测法分开：流式才有速度指标，非流式只看响应时间 */}
          <div className="mt-2 flex items-center gap-2">
            <span className="text-[length:var(--text-table)] text-faint">测法</span>
            <div className="flex rounded-ctl border border-border bg-white/60 p-0.5">
              {[
                { on: true, label: "流式 · 200 字自我介绍" },
                { on: false, label: "非流式 · 只看耗时" },
              ].map((item) => (
                <button
                  key={String(item.on)}
                  type="button"
                  disabled={running}
                  onClick={() => switchMode(item.on)}
                  className={cn(
                    "rounded-[5px] px-2 py-1 text-[length:var(--text-table)] transition disabled:cursor-not-allowed",
                    stream === item.on ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-ink-2",
                  )}
                >
                  {item.label}
                </button>
              ))}
            </div>
          </div>
        </DialogHeader>

        <div className="max-h-[52vh] overflow-y-auto">
          {rows.length === 0 ? (
            <p className="py-6 text-center text-[length:var(--text-page-desc)] text-muted-foreground">这台接入方名下还没有线路。</p>
          ) : (
            <table className="w-full text-[length:var(--text-table)]">
              <thead>
                <tr className="text-left text-[length:var(--text-caption)] tracking-[0.08em] text-faint uppercase">
                  <th className="py-1.5 pr-2 font-medium">线路</th>
                  <th className="py-1.5 pr-2 font-medium">结论</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const verdict = row.result ? probeVerdict(row.result) : null;
                  return (
                    <tr key={row.endpoint.id} className="border-t border-border/60">
                      <td className="py-1.5 pr-2 align-top">
                        <b className="font-mono text-[length:var(--text-mono)] font-medium">{row.endpoint.id}</b>
                        <small className="block text-[length:var(--text-caption)] text-faint">{row.endpoint.model_name}</small>
                      </td>
                      <td className={cn("py-1.5 align-top", verdict?.tone === "ok" ? "text-ok" : verdict?.tone === "warn" ? "text-warn" : verdict?.tone === "bad" ? "text-[#c0392b]" : "text-muted-foreground")}>
                        {row.state === "wait" ? "等着" : null}
                        {row.state === "running" ? (
                          <span className="flex items-center gap-1.5">
                            <Loader2 className="size-3 animate-spin" /> 测试中…
                          </span>
                        ) : null}
                        {row.state === "done" && verdict ? verdict.text : null}
                        {row.state === "failed" ? row.detail : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>

        <DialogFooter className="items-center justify-between gap-2 sm:justify-between">
          <span className="text-[length:var(--text-table)] text-muted-foreground">
            {running ? "已测 " + finished + " / " + rows.length : finished > 0 ? "通 " + ok + " · 可疑 " + warn + " · 不通 " + bad : "还没开始"}
          </span>
          <span className="flex gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={running}>
              关闭
            </Button>
            <Button className="h-8.5 bg-primary" onClick={() => void start()} disabled={running || rows.length === 0}>
              {running ? "测试中…" : finished > 0 ? "再测一遍" : "开始测试"}
            </Button>
          </span>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
