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
import { reloadRegistryDetailed } from "@/lib/gateway";

type Step = "idle" | "loading" | "done" | "failed";

/** 对话里发起的网关重载确认（M12.12-A）：不走 change 文档，确认后才调重载接口并如实报结果。 */
export function ReloadConfirmDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [step, setStep] = useState<Step>("idle");
  const [result, setResult] = useState<{ endpointCount?: number; groupCount?: number } | null>(null);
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
    const res = await reloadRegistryDetailed();
    if (res.ok) {
      setResult({ endpointCount: res.endpointCount, groupCount: res.groupCount });
      setStep("done");
      return;
    }
    setError(res.detail);
    setStep("failed");
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[480px] rounded-card border-border sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">重载网关</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            重新读取登记库并原子替换网关内存快照；失败时保留旧快照。成功或失败都会记一行重载审计。
          </DialogDescription>
        </DialogHeader>

        <div className="py-1 text-[length:var(--text-section-title)]">
          {step === "idle" ? (
            <div className="rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
              确认后会调用管理面的重载接口；网关不可达或配置有问题时会如实失败，不会假报成功。
            </div>
          ) : null}
          {step === "loading" ? (
            <div className="flex items-center gap-2 py-4 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 正在重载网关…
            </div>
          ) : null}
          {step === "done" ? (
            <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-page-desc)] text-ok">
              已重载
              {typeof result?.endpointCount === "number" ? "，当前加载 " + result.endpointCount + " 个接入点" : ""}
              {typeof result?.groupCount === "number" ? "、" + result.groupCount + " 个模型组" : ""}。
            </div>
          ) : null}
          {step === "failed" && error ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">重载失败：{error}</div>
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
              确认重载
            </Button>
          ) : null}
          {step === "failed" ? (
            <Button className="h-8.5 bg-primary" onClick={() => void confirm()}>
              重试重载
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
