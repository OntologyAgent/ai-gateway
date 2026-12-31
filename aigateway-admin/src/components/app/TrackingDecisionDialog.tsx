import { useEffect, useState } from "react";
import { Loader2 } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ignoreTrackingProposal, proposalStatusLabel, rejectTrackingProposal, type TrackingProposalDetail } from "@/lib/tracking";

export type TrackingDecision = {
  action: "ignore" | "reject";
  proposalId: string;
  title: string;
  reason: string;
};

/** 对话表单确认：忽略或驳回一条跟踪提案。只在人点确认后调用跟踪接口写库。 */
export function TrackingDecisionDialog({
  open,
  onOpenChange,
  decision,
  onDone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  decision: TrackingDecision | null;
  onDone?: (updated: TrackingProposalDetail) => void;
}) {
  const [step, setStep] = useState<"idle" | "saving" | "done" | "failed">("idle");
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<TrackingProposalDetail | null>(null);

  useEffect(() => {
    if (!open) return;
    setStep("idle");
    setError(null);
    setResult(null);
  }, [open, decision?.proposalId, decision?.action]);

  const submit = async () => {
    if (!decision) return;
    setStep("saving");
    setError(null);
    try {
      const updated =
        decision.action === "ignore"
          ? await ignoreTrackingProposal(decision.proposalId, decision.reason)
          : await rejectTrackingProposal(decision.proposalId, decision.reason);
      setResult(updated);
      setStep("done");
      onDone?.(updated);
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
      setStep("failed");
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[480px] rounded-card border-border sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">{decision?.action === "ignore" ? "确认忽略跟踪提案" : "确认驳回跟踪提案"}</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            只修改提案状态与跟踪事件，不写入任何配置、不触发重载；理由会随提案与事件保存。
          </DialogDescription>
        </DialogHeader>
        {decision ? (
          <div className="space-y-2 rounded-ctl border border-border/70 bg-white/70 px-3 py-2.5 text-[length:var(--text-section-title)] text-ink-2">
            <div className="font-mono text-[length:var(--text-mono)] text-faint">{decision.proposalId}</div>
            {decision.title ? <div className="font-medium">{decision.title}</div> : null}
            <div className="text-[length:var(--text-table)]">
              <span className="text-faint">理由：</span>
              {decision.reason}
            </div>
          </div>
        ) : null}
        {step === "done" && result ? (
          <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-section-title)] text-ok">
            已处理：提案状态为「{proposalStatusLabel(result.proposal.status)}」。
          </div>
        ) : null}
        {error ? <div className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{error}</div> : null}
        <DialogFooter>
          {step === "done" ? (
            <Button className="h-8.5 bg-primary" onClick={() => onOpenChange(false)}>
              完成
            </Button>
          ) : (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={step === "saving"}>
                取消
              </Button>
              <Button
                className={decision?.action === "reject" ? "h-8.5 bg-warn text-white" : "h-8.5 bg-primary"}
                onClick={() => void submit()}
                disabled={!decision || step === "saving"}
              >
                {step === "saving" ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : null}
                {decision?.action === "ignore" ? "确认忽略" : "确认驳回"}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
