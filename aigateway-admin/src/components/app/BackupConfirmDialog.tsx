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
import { createSystemBackup } from "@/lib/backups";

type Step = "idle" | "loading" | "done" | "failed";

function fmtBytes(value: number | undefined): string {
  if (!value || value < 1) return "0 B";
  if (value < 1024) return value + " B";
  if (value < 1024 * 1024) return (value / 1024).toFixed(1) + " KB";
  return (value / (1024 * 1024)).toFixed(1) + " MB";
}

/** 对话里发起的立即备份确认（M12.12-B）：确认后调用既有 /api/system/backups，不提供恢复。 */
export function BackupConfirmDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [step, setStep] = useState<Step>("idle");
  const [result, setResult] = useState<{ bundle?: string; dirs: number; stores: number; bytes: number } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setStep("idle");
    setResult(null);
    setError(null);
  }, [open]);

  const confirm = async () => {
    setStep("loading");
    setError(null);
    try {
      const res = await createSystemBackup();
      const report = res.report ?? {};
      const stores = report.stores ?? [];
      setResult({
        bundle: report.bundle,
        dirs: (report.dirs ?? []).length,
        stores: stores.length,
        bytes: stores.reduce((sum, item) => sum + (Number(item.bytes) || 0), 0),
      });
      setStep("done");
    } catch (e) {
      setError(e instanceof Error ? e.message : "备份失败");
      setStep("failed");
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[480px] rounded-card border-border sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">立即备份</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            把登记库、身份库、用量库与管理库用 SQLite 一致快照写入所有备份目录，并生成带清单与 SHA-256 的备份包；不返回明文。
            恢复只在停机窗口用命令行 admin restore，本页不提供恢复。
          </DialogDescription>
        </DialogHeader>

        <div className="py-1 text-[length:var(--text-section-title)]">
          {step === "idle" ? (
            <div className="rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
              确认后会调用管理面的立即备份接口；备份完成前请稍候，失败会如实显示原因。
            </div>
          ) : null}
          {step === "loading" ? (
            <div className="flex items-center gap-2 py-4 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 正在生成快照…
            </div>
          ) : null}
          {step === "done" && result ? (
            <div className="space-y-1 rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2.5 text-[length:var(--text-page-desc)] text-ok">
              <div>
                已生成备份{result.bundle ? " " + result.bundle : ""}，写入 {result.dirs} 个目录，{result.stores} 个库
                {result.bytes > 0 ? "（" + fmtBytes(result.bytes) + "）" : ""}。
              </div>
              <div className="text-[length:var(--text-table)] text-ink-2">恢复需在停机窗口执行命令行，且恢复前会自动备份当前文件。</div>
            </div>
          ) : null}
          {step === "failed" && error ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">备份失败：{error}</div>
          ) : null}
        </div>

        <DialogFooter className="gap-2">
          {step === "idle" || step === "loading" || step === "failed" ? (
            <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={step === "loading"}>
              关闭
            </Button>
          ) : null}
          {step === "idle" ? (
            <Button className="h-8.5 bg-primary" onClick={() => void confirm()}>
              确认备份
            </Button>
          ) : null}
          {step === "failed" ? (
            <Button className="h-8.5 bg-primary" onClick={() => void confirm()}>
              重试备份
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
