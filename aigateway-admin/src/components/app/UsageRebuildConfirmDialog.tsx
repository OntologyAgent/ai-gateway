import { useEffect, useState } from "react";
import { Loader2 } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { fetchUsageTimezone, rebuildUsageDaily, type UsageRebuildResponse, type UsageTimezoneInfo } from "@/lib/usage";

type Step = "idle" | "loading" | "done" | "failed";

/** 页面与对话共用的重试重建确认框（#124）：取消或关闭不发请求，确认后调用同一个重试重建接口。 */
export function UsageRebuildConfirmDialog({
  open,
  onOpenChange,
  info,
  onBusyChange,
  onDone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 已有统计时区实况时直接展示；没传就打开时读一次。 */
  info?: UsageTimezoneInfo | null;
  onBusyChange?: (busy: boolean) => void;
  onDone?: () => void;
}) {
  const [step, setStep] = useState<Step>("idle");
  const [current, setCurrent] = useState<UsageTimezoneInfo | null>(info ?? null);
  const [result, setResult] = useState<UsageRebuildResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || info) return;
    let alive = true;
    fetchUsageTimezone()
      .then((value) => {
        if (alive) setCurrent(value);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [open, info]);

  const confirm = async () => {
    setStep("loading");
    setError(null);
    setResult(null);
    onBusyChange?.(true);
    try {
      const res = await rebuildUsageDaily();
      setResult(res);
      if (res.ok) {
        setStep("done");
        onDone?.();
      } else {
        setError(res.rebuild?.detail || res.detail || res.error || "重建失败");
        setStep("failed");
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "重建失败");
      setStep("failed");
    } finally {
      onBusyChange?.(false);
    }
  };

  const loading = step === "loading";
  const label = result?.rebuild?.timezone_label || result?.rebuild?.offset_minutes || current?.label || "当前时区";
  const events = result?.rebuild?.events;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[480px] rounded-card border-border sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">重试重建用量日汇总</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            先重载网关再按当前统计时区全量重建用量日汇总，不改时区；期间用量汇总查询不可用，重建前会先备份用量库。
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-2 py-1 text-[length:var(--text-section-title)]">
          {step === "idle" || step === "loading" ? (
            <div className="space-y-1 rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
              <div>
                <span className="text-faint">当前配置：</span>
                {current ? current.label + "（" + (current.value ?? "UTC") + "）" : "读取中…"}
              </div>
              <div>
                <span className="text-faint">已生成偏移：</span>
                {current ? current.stored_label : "—"}
              </div>
              <div>
                <span className="text-faint">影响：</span>
                按当前统计时区全量重建用量日汇总，重建期间用量汇总查询不可用；重建前会先备份用量库，失败按备份还原。
              </div>
              <div className="text-faint">先重载网关再按当前统计时区重建，不改时区。</div>
            </div>
          ) : null}
          {step === "loading" ? (
            <div className="flex items-center gap-2 py-4 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 正在重载网关并全量重建日汇总…
            </div>
          ) : null}
          {step === "done" && result ? (
            <div className="space-y-1 rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2.5 text-[length:var(--text-page-desc)] text-ok">
              <div>
                网关已重载，日汇总已按 {label} 全量重建{typeof events === "number" ? "（" + events + " 条）" : ""}。
              </div>
            </div>
          ) : null}
          {step === "failed" && error ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
              重建失败：{error}
            </div>
          ) : null}
        </div>

        <DialogFooter className="gap-2">
          {step === "idle" || loading || step === "failed" ? (
            <Button
              variant="outline"
              className="h-8.5"
              onClick={() => onOpenChange(false)}
              disabled={loading}
            >
              关闭
            </Button>
          ) : null}
          {step === "idle" ? (
            <Button className="h-8.5 min-w-24 bg-primary" onClick={() => void confirm()}>
              确认重建
            </Button>
          ) : null}
          {step === "failed" ? (
            <Button
              className="h-8.5 min-w-24 bg-primary"
              onClick={() => void confirm()}
              disabled={loading}
            >
              重试重建
            </Button>
          ) : null}
          {step === "done" ? (
            <Button className="h-8.5 bg-primary" onClick={() => onOpenChange(false)}>
              完成
            </Button>
          ) : null}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
