import { useEffect, useMemo, useState } from "react";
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
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ChangeDiff, ChangeImpact } from "@/components/app/ChangeDiff";
import { operationLabel } from "@/components/app/changeFormat";
import { confirmCardReady, describeModelImpact } from "@/lib/impact";
import { hasLineOps } from "@/lib/providerWizardOps";
import { reloadDisplayAfterRetry, reloadDisplayFromApply, reloadDisplayText, type ReloadDisplay } from "@/lib/changeResult";
import { useGatewayStatus } from "@/hooks/use-gateway-status";
import { applyChange, planChange, reauthForChange, type ApplyResult, type ChangeImpactInfo, type PlanForm, type PlanReport } from "@/lib/changes";
import { rebuildUsageDaily, type UsageRebuildResponse } from "@/lib/usage";

type Step = "planning" | "review" | "applying" | "done" | "failed";

/** 预览 → 二次确认 → 应用 → 重载，一条链路。应用永远由网关二进制执行。 */
export function PlanApplyDialog({
  open,
  onOpenChange,
  title,
  ops,
  proposalId,
  form,
  onApplied,
  onSecret,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  ops: Record<string, unknown>[] | null;
  /** V1.2 WP5B：带提案编号时服务端校验文档与提案一致，确认成功后回写提案状态。 */
  proposalId?: string;
  /** #237：表单当前值声明，服务端按同一套字段规则在计划前完整校验。 */
  form?: PlanForm | null;
  onApplied: () => void;
  /** 签发用：apply 成功时把明文交给调用方。明文不进这个对话框的状态。 */
  onSecret?: (secret: string) => void;
}) {
  const [step, setStep] = useState<Step>("planning");
  const [report, setReport] = useState<PlanReport | null>(null);
  const [impact, setImpact] = useState<ChangeImpactInfo | undefined>(undefined);
  const [token, setToken] = useState<string | null>(null);
  const [result, setResult] = useState<ApplyResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [plannedReason, setPlannedReason] = useState("");
  const [reauthRequired, setReauthRequired] = useState(false);
  const [reauthOps, setReauthOps] = useState<string[]>([]);
  const [password, setPassword] = useState("");
  const [reloading, setReloading] = useState(false);
  const [reloadDisplay, setReloadDisplay] = useState<ReloadDisplay>({ status: "none" });
  const [retrying, setRetrying] = useState(false);
  const [retryOutcome, setRetryOutcome] = useState<UsageRebuildResponse | null>(null);
  const [retryError, setRetryError] = useState<string | null>(null);
  const { reload } = useGatewayStatus();

  const opsKey = useMemo(() => (ops ? JSON.stringify(ops) : ""), [ops]);
  const timezoneChange = (ops ?? []).some(
    (item) => item.op === "setting.upsert" && item.key === "usage.day_offset"
  );

  useEffect(() => {
    if (!open || !ops) return;
    let alive = true;
    setStep("planning");
    setReport(null);
    setImpact(undefined);
    setResult(null);
    setError(null);
    setToken(null);
    setReloading(false);
    setReloadDisplay({ status: "none" });
    setReason(title);
    setPlannedReason(title);
    setPassword("");
    setReauthRequired(false);
    setReauthOps([]);
    setRetrying(false);
    setRetryOutcome(null);
    setRetryError(null);
    planChange(ops, title, proposalId, form)
      .then((res) => {
        if (!alive) return;
        setReport(res.report);
        setImpact(res.impact);
        setToken(res.change_token);
        setReauthRequired(Boolean(res.reauth?.required));
        setReauthOps(res.reauth?.ops ?? []);
        setStep("review");
      })
      .catch((e: Error) => {
        if (!alive) return;
        setError(e.message);
        setStep("failed");
      });
    return () => {
      alive = false;
    };
    // opsKey 覆盖内容变化；ops 只在 key 变化时使用
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, opsKey, title, proposalId, form]);

  /** 原因改了就得重新 dry-run：一次性 token 绑定的是「这份计划」，不是「这堆 ops」。 */
  const confirm = async (currentOps: Record<string, unknown>[]) => {
    setStep("applying");
    setError(null);
    try {
      let usableToken = token;
      let needReauth = reauthRequired;
      if (reason.trim() !== plannedReason) {
        const replanned = await planChange(currentOps, reason.trim(), proposalId, form);
        setReport(replanned.report);
        setImpact(replanned.impact);
        setToken(replanned.change_token);
        setPlannedReason(reason.trim());
        setReauthRequired(Boolean(replanned.reauth?.required));
        setReauthOps(replanned.reauth?.ops ?? []);
        usableToken = replanned.change_token;
        needReauth = Boolean(replanned.reauth?.required);
        if (!replanned.report.ok || !usableToken) {
          setStep("review");
          return;
        }
      }
      if (!usableToken) {
        setStep("review");
        return;
      }
      // M9.4：敏感操作在应用前核对当前密码，换绑定这份计划的一次性再认证凭证
      let proof: string | undefined;
      if (needReauth) {
        if (!password) {
          setError("敏感操作需要输入当前密码再次验证。");
          setStep("review");
          return;
        }
        try {
          proof = await reauthForChange(usableToken, password);
        } catch (e) {
          setError(e instanceof Error ? e.message : "二次验证失败");
          setStep("review");
          return;
        }
      }
      setPassword("");
      // 签发用：明文经回调直接交给调用方，不进这个对话框的状态；交过了就直接关掉，让调用方去显示明文卡
      let handedOver = false;
      const res = await applyChange(
        usableToken,
        (secret) => {
          handedOver = true;
          onSecret?.(secret);
        },
        proof
      );
      setResult(res);
      setReloadDisplay(reloadDisplayFromApply(res.reload));
      setStep("done");
      onApplied();
      if (handedOver) onOpenChange(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "应用失败");
      setStep("failed");
    }
  };

  const retryReload = async () => {
    setReloading(true);
    try {
      const retry = await reload().catch(() => ({ ok: false as const, detail: "重载失败" }));
      setReloadDisplay((current) => reloadDisplayAfterRetry(current, retry));
    } finally {
      setReloading(false);
    }
  };

  const retryRebuild = async () => {
    setRetrying(true);
    setRetryError(null);
    try {
      const res = await rebuildUsageDaily();
      setRetryOutcome(res);
      if (res.ok) onApplied();
    } catch (e) {
      setRetryError(e instanceof Error ? e.message : "重建失败");
    } finally {
      setRetrying(false);
    }
  };

  // M12.4：确认卡三项必填——改了什么、影响哪些模型组、是否需要重载。缺一项不给确认。
  const changes = report?.changes ?? [];
  const whatLine =
    changes.length === 0
      ? ""
      : changes.length + " 条——" + changes.map((change) => operationLabel(change.op) + " " + change.id).join("；");
  const modelLine = describeModelImpact(impact, changes);
  const reloadLine = report
    ? report.reload_required
      ? timezoneChange
        ? "需要，应用后会自动重载并重建用量日汇总"
        : "需要，应用后会自动重载"
      : "不需要重载"
    : "";
  const threeReady = confirmCardReady(whatLine, modelLine, reloadLine);

  const applied = result?.exit_code === 0;
  const reloadText = reloadDisplayText(reloadDisplay);
  const effectiveReload = retryOutcome?.reload ?? result?.reload;
  const reloadOk = effectiveReload?.ok === true;
  const reloadFailed = timezoneChange
    ? effectiveReload?.called === true && effectiveReload?.ok === false
    : reloadDisplay.status === "failed";
  const effectiveRebuild = timezoneChange ? retryOutcome?.rebuild ?? result?.rebuild : undefined;
  const rebuildFailed =
    applied && reloadOk && effectiveRebuild !== undefined && effectiveRebuild.ok === false;
  const rebuildOk = applied && reloadOk && effectiveRebuild?.ok === true;
  const rebuiltLabel =
    effectiveRebuild?.timezone_label ??
    (typeof effectiveRebuild?.offset_minutes === "number" ? String(effectiveRebuild.offset_minutes) : "当前时区");
  const rebuiltEvents = typeof effectiveRebuild?.events === "number" ? effectiveRebuild.events : 0;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[560px] rounded-card border-border sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">{title}</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            先 dry-run 校验并算差异，确认后才落库；落库由网关二进制执行，管理面不直接写库。
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[52vh] overflow-y-auto py-1">
          {step === "planning" ? (
            <div className="flex items-center gap-2 py-8 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 正在校验并计算差异…
            </div>
          ) : null}

          {step === "review" && report ? (
            <div className="space-y-3">
              <div className="space-y-1.5">
                <Label htmlFor="change-reason" className="text-[length:var(--text-table)] text-ink-2">变更原因（进审计，谁看记录时都靠它）</Label>
                <Input
                  id="change-reason"
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="为什么改"
                  maxLength={200}
                  className="h-9 rounded-ctl text-[length:var(--text-control)]"
                />
              </div>
              {report.ok && reauthRequired ? (
                <div className="space-y-1.5 rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2.5">
                  <Label htmlFor="reauth-password" className="text-[length:var(--text-table)] text-ink-2">
                    当前密码（敏感操作二次验证）
                  </Label>
                  <Input
                    id="reauth-password"
                    type="password"
                    autoComplete="current-password"
                    value={password}
                    onChange={(e) => {
                      setPassword(e.target.value);
                      if (error) setError(null);
                    }}
                    placeholder="输入当前账号密码"
                    className="h-9 rounded-ctl text-[length:var(--text-control)]"
                  />
                  <p className="text-[length:var(--text-caption)] text-faint">
                    敏感操作（{reauthOps.map(operationLabel).join("、") || "密钥 / 上游密钥"}）应用前要再次验证当前账号；验证凭证一次性使用且只对这份计划有效，页面不保存密码。
                  </p>
                </div>
              ) : null}
              {error ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{error}</div>
              ) : null}
              {report.ok ? (
                <div className="space-y-1 rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
                  <div>
                    <span className="text-faint">改了什么：</span>
                    <span className={whatLine ? "" : "text-warn"}>{whatLine || "这份计划没有任何改动"}</span>
                  </div>
                  <div>
                    <span className="text-faint">影响哪些模型组：</span>
                    <span className={modelLine ? "" : "text-warn"}>{modelLine || "影响面算不出来"}</span>
                  </div>
                  <div>
                    <span className="text-faint">是否需要重载：</span>
                    <span className={reloadLine ? "" : "text-warn"}>{reloadLine || "未知"}</span>
                  </div>
                  {threeReady ? null : (
                    <p className="text-[length:var(--text-caption)] text-warn">三项必须都有，缺一项不给确认按钮。</p>
                  )}
                </div>
              ) : null}
              {report.ok && !hasLineOps(ops ?? []) ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                  本次不生成任何线路，接入方将缺线路，可稍后在详情页补线路
                </div>
              ) : null}
              {report.ok ? <ChangeImpact changes={report.changes} impact={impact} /> : null}
              <ChangeDiff changes={report.changes} />
              {report.errors.length > 0 ? (
                <div className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2">
                  <p className="mb-1 text-[length:var(--text-table)] text-warn">校验没通过——网关按读路径的同一套规则校验，下面是它的原文：</p>
                  <ul className="space-y-1 text-[length:var(--text-section-title)] text-warn">
                    {report.errors.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
              <p className="text-[length:var(--text-table)] text-faint">
                {report.ok ? (report.reload_required ? "应用后网关需要重载才生效，这里会顺带调用重载。" : "这份变更不需要重载。") : "改完表单字段再预览一次。"}
              </p>
            </div>
          ) : null}

          {step === "applying" ? (
            <div className="flex items-center gap-2 py-8 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" />{" "}
              {timezoneChange ? "正在保存时区、重载网关并重建用量日汇总…" : "正在落库…"}
            </div>
          ) : null}

          {step === "done" && result ? (
            <div className="space-y-2.5">
              {applied ? (
                <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-page-desc)] text-ok">
                  已落库 · {result.report?.replayed ? "内容与上次一致，按幂等重放处理" : "变更号 " + result.change_id}
                </div>
              ) : (
                <div className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  未生效（退出码 {result.exit_code}）
                  {result.report?.errors?.length ? "：" + result.report.errors.join("；") : ""}
                </div>
              )}
              {applied && (result.report?.notes ?? []).length > 0 ? (
                <div className="space-y-1 rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-section-title)] leading-relaxed text-ink-2">
                  {result.report?.notes?.map((note) => (
                    <p key={note}>{note}</p>
                  ))}
                </div>
              ) : null}
              {applied && !timezoneChange && reloadText ? (
                <div
                  className={
                    reloadFailed
                      ? "rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn"
                      : "rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-page-desc)] text-ink-2"
                  }
                >
                  {reloadText}
                </div>
              ) : null}
              {rebuildOk && effectiveRebuild ? (
                <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-page-desc)] text-ok">
                  已保存统计时区、网关已重载、日汇总已按 {rebuiltLabel} 重建（{rebuiltEvents} 条）。
                </div>
              ) : null}
              {rebuildFailed && effectiveRebuild ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  已保存时区并已重载网关，但日汇总重建失败：{effectiveRebuild.detail ?? "重建失败"}。可重试重建，不改时区。
                </div>
              ) : null}
              {applied && timezoneChange && reloadFailed ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  已落库、未重载：{effectiveReload?.detail ?? "重载失败"}。网关仍在用旧快照
                  {timezoneChange ? "，日汇总也未重建，可重试重载并重建" : ""}。
                </div>
              ) : null}
              {retryError ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  重试失败：{retryError}
                </div>
              ) : null}
            </div>
          ) : null}

          {step === "failed" && error ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">{error}</div>
          ) : null}
        </div>

        <DialogFooter className="gap-2">
          {step === "review" && report ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)}>
                取消
              </Button>
              <Button
                className="h-8.5 bg-primary"
                disabled={!report.ok || !token || reason.trim().length === 0 || !impact?.available || !threeReady || (reauthRequired && password.length === 0)}
                onClick={() => void confirm(ops ?? [])}
              >
                确认并应用
              </Button>
            </>
          ) : null}
          {step === "done" && timezoneChange && (reloadFailed || rebuildFailed) ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={retrying}>
                关闭
              </Button>
              <Button className="h-8.5 bg-primary" onClick={() => void retryRebuild()} disabled={retrying}>
                {retrying ? "正在重试…" : reloadFailed ? "重试重载并重建" : "重试重建"}
              </Button>
            </>
          ) : null}
          {step === "done" && !timezoneChange && reloadFailed ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => void retryReload()} disabled={reloading}>
                {reloading ? "重载中…" : "重试重载"}
              </Button>
              <Button className="h-8.5 bg-primary" onClick={() => onOpenChange(false)}>
                关闭
              </Button>
            </>
          ) : null}
          {step === "done" && !(reloadFailed || rebuildFailed) ? (
            <Button className="h-8.5 bg-primary" onClick={() => onOpenChange(false)}>
              完成
            </Button>
          ) : null}
          {step === "failed" || step === "planning" || step === "applying" ? (
            <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={step === "applying"}>
              {step === "planning" ? "取消预览" : "关闭"}
            </Button>
          ) : null}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
