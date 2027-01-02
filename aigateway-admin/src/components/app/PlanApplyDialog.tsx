import { useEffect, useMemo, useRef, useState } from "react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { ChangeDiff, ChangeImpact } from "@/components/app/ChangeDiff";
import { operationLabel } from "@/components/app/changeFormat";
import { confirmCardReady, describeModelImpact } from "@/lib/impact";
import { hasLineOps } from "@/lib/providerWizardOps";
import { previewConfirm, type ConfirmActionResult, type ConfirmInfo } from "@/lib/confirm";
import { reloadGatewayState } from "@/lib/gateway-store";
import { rebuildUsageDaily } from "@/lib/usage";
import {
  applyChange,
  errorTextOf,
  planChange,
  reauthForChange,
  type ChangeImpactInfo,
  type PlanForm,
  type PlanReport,
} from "@/lib/changes";

/** 预览 → 二次确认 → 应用 → 重载（统计时区重建），一条链路。确认卡用共享组件，应用永远由网关二进制执行。 */
export function PlanApplyDialog({
  open,
  onOpenChange,
  title,
  ops,
  proposalId,
  form,
  followingOps,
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
  /** #201：多段流程后续各段的 ops；后续段会建线路时，当前段不提示「本次不生成任何线路」。 */
  followingOps?: Record<string, unknown>[] | null;
  onApplied: () => void;
  /** 签发用：apply 成功时把明文交给调用方。明文不进这个对话框的状态。 */
  onSecret?: (secret: string) => void;
}) {
  const [reportKey, setReportKey] = useState<string | null>(null);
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
  // #431：当前段身份（操作内容、标题、提案、表单）构成确认会话键；切段即重挂载确认卡并重新生成计划，
  // 旧段的结果、错误、密码与令牌不会落到新段。
  const formKey = form ? JSON.stringify(form) : "";
  const segmentKey = opsKey + "|" + title + "|" + (proposalId ?? "") + "|" + formKey;
  const segmentReady = reportKey === segmentKey;
  const segmentKeyRef = useRef(segmentKey);
  useEffect(() => {
    segmentKeyRef.current = segmentKey;
  }, [segmentKey]);
  const timezoneChange = (ops ?? []).some(
    (item) => item.op === "setting.upsert" && item.key === "usage.day_offset",
  );

  useEffect(() => {
    if (!open || !ops) {
      setReportKey(null);
      setLoading(false);
      return;
    }
    let alive = true;
    setReportKey(null);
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
        setReportKey(segmentKey);
        setLoading(false);
      })
      .catch((e: Error) => {
        if (!alive) return;
        setPlanError(e.message);
        // 计划被服务端拒绝（如字段校验 422）时也要结束当前段的加载态，露出服务端字段与原因。
        setReportKey(segmentKey);
        setLoading(false);
      });
    return () => {
      alive = false;
    };
    // opsKey/segmentKey 覆盖内容与段身份变化；ops 只在 key 变化时使用
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, opsKey, segmentKey, title, proposalId, form]);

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
  const fallbackConfirm: ConfirmInfo | null = report
    ? {
        what: whatLine,
        model_groups: modelLine,
        reload: reloadLine,
        confirmable: threeReady,
        missing: [],
      }
    : null;
  const confirmInfo = segmentReady ? (confirm ?? fallbackConfirm) : null;

  const runApply = async (password: string): Promise<ConfirmActionResult> => {
    const applyKey = segmentKey;
    let usableToken = token;
    let needReauth = reauthRequired;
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
      needReauth = Boolean(replanned.reauth?.required);
      if (!replanned.report.ok || !usableToken || !replanned.confirm?.confirmable) {
        return {
          ok: false,
          failure: "这份计划不可确认：" + (replanned.confirm?.missing?.join("；") || "缺项或未通过校验"),
        };
      }
    }
    if (!usableToken) return { ok: false, failure: "这份计划不可确认：缺少变更令牌" };
    let proof: string | undefined;
    if (needReauth) {
      if (!password) return { ok: false, failure: "敏感操作需要输入当前密码再次验证。" };
      try {
        proof = await reauthForChange(usableToken, password);
      } catch (e) {
        return { ok: false, failure: e instanceof Error ? e.message : "二次验证失败" };
      }
    }
    let handedOver = false;
    try {
      const result = await applyChange(
        usableToken,
        (secret) => {
          handedOver = true;
          onSecret?.(secret);
        },
        proof
      );
      // 未生效不算已应用：不推进多段队列，留在确认卡内显示失败原因供重试
      if (result.exit_code !== 0) {
        if (handedOver) onOpenChange(false);
        const errors =
          result.report?.errors?.join("；") ||
          (result.detail
            ? result.detail
            : typeof result.exit_code === "number"
              ? "退出码 " + result.exit_code
              : errorTextOf(result, 0));
        const failure =
          typeof result.exit_code === "number"
            ? "未生效（退出码 " + result.exit_code + "）：" + errors
            : "未生效：" + errors;
        return { ok: false, failure, reload: result.reload };
      }
      // 重放与中断补完的提示由 apply 响应带回（预览报告没有 notes），结果卡按这份报告展示
      const notes = result.report?.notes ?? [];
      let message =
        "已落库 · " +
        (result.report?.replayed ? "内容与上次一致，按幂等重放处理" : "变更号 " + result.change_id) +
        (notes.length > 0 ? "；" + notes.join("；") : "");
      let warning: string | undefined;
      let retryLabel: string | undefined;
      const reloadFailed = result.reload?.called === true && result.reload?.ok === false;
      if (timezoneChange) {
        const rebuild = result?.rebuild;
        if (reloadFailed) {
          retryLabel = "重试重载并重建";
          warning = "统计时区已变更，日汇总未重建，可重试重载并重建。";
        } else if (rebuild && rebuild.ok === false) {
          warning =
            "已保存时区并已重载网关，但日汇总重建失败：" + (rebuild.detail ?? "重建失败") + "。可重试重建，不改时区。";
          retryLabel = "重试重建";
        } else if (rebuild && rebuild.ok === true) {
          const label =
            rebuild.timezone_label ??
            (typeof rebuild.offset_minutes === "number" ? String(rebuild.offset_minutes) : "当前时区");
          const events = typeof rebuild.events === "number" ? rebuild.events : 0;
          message =
            message +
            "；已保存统计时区、网关已重载、日汇总已按 " +
            label +
            " 重建（" +
            events +
            " 条）。";
        }
      }
      const outcome: ConfirmActionResult = { ok: true, message, reload: result.reload, warning, retryLabel };
      // 旧段异步回执不写入新段：只有仍停留在同一段时才回写结果态或推进队列
      const stillCurrent = segmentKeyRef.current === applyKey;
      if (stillCurrent) setAppliedMessage(message);
      // 重载失败时保留当前段结果卡（已落库、未重载 + 重试重载），不推进后续段；重试成功后再推进
      if (stillCurrent && !reloadFailed) onApplied();
      if (handedOver) onOpenChange(false);
      return outcome;
    } catch (e) {
      return { ok: false, failure: e instanceof Error ? e.message : "应用失败" };
    }
  };

  const retryAfterFailure = async (): Promise<ConfirmActionResult> => {
    const retryKey = segmentKey;
    if (timezoneChange) {
      const base = appliedMessage || "已落库";
      try {
        const outcome = await rebuildUsageDaily();
        const reloadInfo = outcome.reload;
        const rebuild = outcome.rebuild;
        if (reloadInfo?.called === true && reloadInfo.ok === false) {
          return {
            ok: true,
            message: base,
            reload: reloadInfo,
            warning: "统计时区已变更，日汇总未重建，可重试重载并重建。",
            retryLabel: "重试重载并重建",
          };
        }
        if (!outcome.ok || rebuild?.ok === false) {
          return {
            ok: true,
            message: base,
            reload: reloadInfo,
            warning:
              "已保存时区并已重载网关，但日汇总重建失败：" +
              (rebuild?.detail ?? outcome.detail ?? outcome.error ?? "重建失败") +
              "。可重试重建，不改时区。",
            retryLabel: "重试重建",
          };
        }
        const label =
          rebuild?.timezone_label ??
          (typeof rebuild?.offset_minutes === "number" ? String(rebuild.offset_minutes) : "当前时区");
        const events = typeof rebuild?.events === "number" ? rebuild.events : 0;
        // 重试重载并重建成功，且仍停留在当前段：推进后续段（多段队列由 onApplied 推进）
        if (segmentKeyRef.current === retryKey) onApplied();
        return {
          ok: true,
          message: base + "；已保存统计时区、网关已重载、日汇总已按 " + label + " 重建（" + events + " 条）。",
          reload: reloadInfo,
        };
      } catch (e) {
        return {
          ok: true,
          message: base,
          reload: { called: true, ok: true, detail: null },
          warning:
            "已保存时区并已重载网关，但日汇总重建失败：" +
            (e instanceof Error ? e.message : "重建失败") +
            "。可重试重建，不改时区。",
          retryLabel: "重试重建",
        };
      }
    }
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
      // 重试重载成功，且仍停留在当前段：推进后续段（多段队列由 onApplied 推进）
      if (segmentKeyRef.current === retryKey) onApplied();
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
      key={segmentKey}
      open={open}
      onOpenChange={onOpenChange}
      title={title}
      description="先 dry-run 校验并算差异，确认后才落库；落库由网关二进制执行，管理面不直接写库。"
      confirm={confirmInfo}
      loading={loading || !segmentReady}
      previewError={planError}
      reauth={Boolean(report?.ok && reauthRequired)}
      reauthHint={reauthHint}
      confirmLabel="确认并应用"
      runningLabel={timezoneChange ? "正在保存时区、重载网关并重建用量日汇总…" : "正在落库…"}
      extraDisabled={!report?.ok || !impact?.available || !threeReady || reason.trim().length === 0 || !token || !segmentReady}
      onConfirm={runApply}
      onRetryReload={retryAfterFailure}
    >
      {report && segmentReady ? (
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
          {report.ok && !hasLineOps(ops ?? []) && !hasLineOps(followingOps ?? []) ? (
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
            {report.ok
              ? report.reload_required
                ? timezoneChange
                  ? "应用后网关需要重载才生效，这里会顺带调用重载并重建用量日汇总。"
                  : "应用后网关需要重载才生效，这里会顺带调用重载。"
                : "这份变更不需要重载。"
              : "改完表单字段再预览一次。"}
          </p>
        </div>
      ) : null}
    </ActionConfirmDialog>
  );
}
