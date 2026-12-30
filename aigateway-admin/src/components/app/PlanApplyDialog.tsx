import { useEffect, useMemo, useState } from "react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { ChangeDiff, ChangeImpact } from "@/components/app/ChangeDiff";
import { operationLabel } from "@/components/app/changeFormat";
import { describeModelImpact, confirmCardReady } from "@/lib/impact";
import { previewConfirm, type ConfirmActionResult, type ConfirmInfo } from "@/lib/confirm";
import { reloadGatewayState } from "@/lib/gateway-store";
import {
  applyChange,
  planChange,
  reauthForChange,
  type ChangeImpactInfo,
  type PlanForm,
  type PlanReport,
} from "@/lib/changes";

/** 预览 → 二次确认 → 应用 → 重载，一条链路。确认卡用共享组件，应用永远由网关二进制执行。 */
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
  const [loading, setLoading] = useState(false);
  const [planError, setPlanError] = useState<string | null>(null);
  const [report, setReport] = useState<PlanReport | null>(null);
  const [impact, setImpact] = useState<ChangeImpactInfo | undefined>(undefined);
  const [confirm, setConfirm] = useState<ConfirmInfo | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [plannedReason, setPlannedReason] = useState("");
  const [reauthRequired, setReauthRequired] = useState(false);
  const [reauthOps, setReauthOps] = useState<string[]>([]);
  const [appliedMessage, setAppliedMessage] = useState("已落库");

  const opsKey = useMemo(() => (ops ? JSON.stringify(ops) : ""), [ops]);

  useEffect(() => {
    if (!open || !ops) return;
    let alive = true;
    setLoading(true);
    setPlanError(null);
    setReport(null);
    setImpact(undefined);
    setConfirm(null);
    setToken(null);
    setReason(title);
    setPlannedReason(title);
    setReauthRequired(false);
    setReauthOps([]);
    setAppliedMessage("已落库");
    planChange(ops, title, proposalId, form)
      .then((res) => {
        if (!alive) return;
        setReport(res.report);
        setImpact(res.impact);
        setConfirm(res.confirm ?? null);
        setToken(res.change_token);
        setReauthRequired(Boolean(res.reauth?.required));
        setReauthOps(res.reauth?.ops ?? []);
        setLoading(false);
      })
      .catch((e: Error) => {
        if (!alive) return;
        setPlanError(e.message);
        setLoading(false);
      });
    return () => {
      alive = false;
    };
    // opsKey 覆盖内容变化；ops 只在 key 变化时使用
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, opsKey, title, proposalId, form]);

  const changes = report?.changes ?? [];
  const whatLine =
    changes.length === 0
      ? ""
      : changes.length + " 条——" + changes.map((change) => operationLabel(change.op) + " " + change.id).join("；");
  const modelLine = describeModelImpact(impact, changes);
  const reloadLine = report ? (report.reload_required ? "需要，应用后会自动重载" : "不需要重载") : "";
  const fallbackConfirm: ConfirmInfo | null = report
    ? {
        what: whatLine,
        model_groups: modelLine,
        reload: reloadLine,
        confirmable: confirmCardReady(whatLine, modelLine, reloadLine),
        missing: [],
      }
    : null;
  const confirmInfo = confirm ?? fallbackConfirm;

  const runApply = async (password: string): Promise<ConfirmActionResult> => {
    let usableToken = token;
    let currentReport = report;
    let currentReauth = reauthRequired;
    if (reason.trim() !== plannedReason) {
      const replanned = await planChange(ops ?? [], reason.trim(), proposalId, form);
      setReport(replanned.report);
      setImpact(replanned.impact);
      setConfirm(replanned.confirm ?? null);
      setToken(replanned.change_token);
      setPlannedReason(reason.trim());
      setReauthRequired(Boolean(replanned.reauth?.required));
      setReauthOps(replanned.reauth?.ops ?? []);
      usableToken = replanned.change_token;
      currentReport = replanned.report;
      currentReauth = Boolean(replanned.reauth?.required);
      if (!replanned.report.ok || !usableToken || !replanned.confirm?.confirmable) {
        return {
          ok: false,
          failure: "这份计划不可确认：" + (replanned.confirm?.missing?.join("；") || "缺项或未通过校验"),
        };
      }
    }
    if (!usableToken) return { ok: false, failure: "这份计划不可确认：缺少变更令牌" };
    let proof: string | undefined;
    if (currentReauth) {
      if (!password) return { ok: false, failure: "敏感操作需要输入当前密码再次验证。" };
      try {
        proof = await reauthForChange(usableToken, password);
      } catch (e) {
        return { ok: false, failure: e instanceof Error ? e.message : "二次验证失败" };
      }
    }
    let handedOver = false;
    try {
      const res = await applyChange(
        usableToken,
        (secret) => {
          handedOver = true;
          onSecret?.(secret);
        },
        proof,
      );
      onApplied();
      if (handedOver) onOpenChange(false);
      if (res.exit_code !== 0) {
        const errors = res.report?.errors?.join("；") || res.detail || "退出码 " + res.exit_code;
        return { ok: false, failure: "未生效（退出码 " + res.exit_code + "）：" + errors, reload: res.reload };
      }
      const base =
        "已落库 · " +
        (res.report?.replayed ? "内容与上次一致，按幂等重放处理" : "变更号 " + res.change_id) +
        ((currentReport?.notes ?? []).length > 0 ? "；" + currentReport?.notes?.join("；") : "");
      setAppliedMessage(base);
      return { ok: true, message: base, reload: res.reload };
    } catch (e) {
      return { ok: false, failure: e instanceof Error ? e.message : "应用失败" };
    }
  };

  const retryReload = async (): Promise<ConfirmActionResult> => {
    try {
      const preview = await previewConfirm("reload", "gateway", {});
      if (!preview.confirm.confirmable || !preview.confirm_token) {
        return {
          ok: true,
          message: appliedMessage,
          reload: { called: true, ok: false, detail: preview.confirm.missing.join("；") || "确认信息不完整" },
        };
      }
      const res = await reloadGatewayState({ confirmToken: preview.confirm_token });
      if (!res.ok) {
        return {
          ok: true,
          message: appliedMessage,
          reload: { called: true, ok: false, detail: res.detail },
        };
      }
      return {
        ok: true,
        message: appliedMessage,
        reload: { called: true, ok: true, detail: null, endpoint_count: res.loadedEndpointCount },
      };
    } catch (e) {
      return {
        ok: true,
        message: appliedMessage,
        reload: { called: true, ok: false, detail: e instanceof Error ? e.message : "重载失败" },
      };
    }
  };

  const reauthHint =
    "敏感操作（" +
    (reauthOps.map(operationLabel).join("、") || "密钥 / 上游密钥") +
    "）应用前要再次验证当前账号；验证凭证一次性使用且只对这份计划有效，页面不保存密码。";

  return (
    <ActionConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      title={title}
      description="先 dry-run 校验并算差异，确认后才落库；落库由网关二进制执行，管理面不直接写库。"
      confirm={confirmInfo}
      loading={loading}
      previewError={planError}
      reauth={Boolean(report?.ok && reauthRequired)}
      reauthHint={reauthHint}
      confirmLabel="确认并应用"
      extraDisabled={!report?.ok || reason.trim().length === 0}
      onConfirm={runApply}
      onRetryReload={retryReload}
    >
      {report ? (
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="change-reason" className="text-[length:var(--text-table)] text-ink-2">
              变更原因（进审计，谁看记录时都靠它）
            </Label>
            <Input
              id="change-reason"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="为什么改"
              maxLength={200}
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </div>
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
    </ActionConfirmDialog>
  );
}
