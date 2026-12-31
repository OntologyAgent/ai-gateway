import { useEffect, useState } from "react";
import { Loader2 } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { formValuesEqual } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import {
  changeLevelLabel,
  changeTypeLabel,
  fetchTrackingProposalDetail,
  ignoreTrackingProposal,
  isPriceProposal,
  proposalStatusLabel,
  rejectTrackingProposal,
  revisionReasonLabel,
  trackingEventLabel,
  updateTrackingProposal,
  type TrackingProposal,
  type TrackingProposalDetail,
} from "@/lib/tracking";
import { utcStampOrDash as formatTime } from "@/lib/time";

type Notice = { tone: "ok" | "warn"; text: string };

/** 跟踪提案详情 Sheet（V1.2 WP5B）：结构化发现、证据、修订与生命周期事件；待处理提案可编辑 / 忽略 / 驳回 / 按提案预填表单。 */
export function TrackingProposalDetailSheet({
  proposalId,
  refreshToken,
  canWrite,
  canPrice,
  onClose,
  onNotice,
  onChanged,
  onPrefill,
}: {
  /** null = 关闭；切换或重新打开同一条提案都会重新读取详情。 */
  proposalId: string | null;
  /** 外部刷新信号（例如应用提案后立即重读当前提案）；递增触发重读。 */
  refreshToken: number;
  canWrite: boolean;
  canPrice: boolean;
  onClose: () => void;
  onNotice: (notice: Notice) => void;
  onChanged: () => void;
  onPrefill: (proposal: TrackingProposal) => void | Promise<void>;
}) {
  const [detail, setDetail] = useState<TrackingProposalDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [editOpen, setEditOpen] = useState(false);
  const [editTitle, setEditTitle] = useState("");
  const [editSummary, setEditSummary] = useState("");
  const [editFields, setEditFields] = useState("");
  const [editFrom, setEditFrom] = useState("");
  const [editTo, setEditTo] = useState("");
  const [editReview, setEditReview] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);
  const [editFieldErrors, setEditFieldErrors] = useState<{ title?: string; fields?: string }>({});
  const [savingEdit, setSavingEdit] = useState(false);
  const [decisionAction, setDecisionAction] = useState<"ignore" | "reject" | null>(null);
  const [decisionReason, setDecisionReason] = useState("");
  const [decisionFieldError, setDecisionFieldError] = useState<string | null>(null);
  const writer = useWriteConfirm();

  useEffect(() => {
    if (!proposalId) return;
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    setEditOpen(false);
    setEditError(null);
    setEditFieldErrors({});
    setDecisionAction(null);
    setDecisionReason("");
    setDecisionFieldError(null);
    let cancelled = false;
    fetchTrackingProposalDetail(proposalId)
      .then((payload) => {
        if (!cancelled) setDetail(payload);
      })
      .catch((e: unknown) => {
        if (!cancelled) setDetailError(e instanceof Error ? e.message : "提案详情读取失败");
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [proposalId, refreshToken]);

  const canActOnProposal = (proposal: TrackingProposal) =>
    isPriceProposal(proposal.change_type) ? canPrice : canWrite;

  const startEdit = () => {
    if (!detail) return;
    const p = detail.proposal;
    setEditTitle(p.title);
    setEditSummary(p.payload.summary || "");
    setEditFields(JSON.stringify(p.payload.proposed_fields ?? {}, null, 2));
    setEditFrom(p.effective_from || "");
    setEditTo(p.effective_to || "");
    setEditReview(Boolean(p.payload.requires_review));
    setEditError(null);
    setEditFieldErrors({});
    setDecisionAction(null);
    setDecisionFieldError(null);
    setEditOpen(true);
  };

  const saveEdit = async () => {
    if (!detail) return;
    const next: { title?: string; fields?: string } = {};
    let fields: Record<string, unknown> = {};
    try {
      const parsed: unknown = JSON.parse(editFields || "{}");
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        next.fields = "拟改字段必须是 JSON 对象";
      } else {
        fields = parsed as Record<string, unknown>;
      }
    } catch {
      next.fields = "拟改字段必须是合法 JSON 对象";
    }
    if (!editTitle.trim()) next.title = "标题必填";
    setEditFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    setSavingEdit(true);
    setEditError(null);
    try {
      const updated = await updateTrackingProposal(detail.proposal.id, {
        title: editTitle.trim(),
        summary: editSummary.trim(),
        proposed_fields: fields,
        requires_review: editReview,
        effective_from: editFrom.trim() ? editFrom.trim() : null,
        effective_to: editTo.trim() ? editTo.trim() : null,
      });
      setDetail(updated);
      setEditOpen(false);
      onNotice({ tone: "ok", text: "已保存提案修订：" + detail.proposal.id });
      onChanged();
    } catch (e) {
      setEditError(e instanceof Error ? e.message : "保存提案失败");
    } finally {
      setSavingEdit(false);
    }
  };

  const submitDecision = () => {
    if (!detail || !decisionAction) return;
    const reason = decisionReason.trim();
    if (!reason) {
      setDecisionFieldError("请填写理由");
      return;
    }
    setDecisionFieldError(null);
    const action = decisionAction;
    const proposalId = detail.proposal.id;
    writer.open({
      kind: action === "ignore" ? "tracking_proposal_ignore" : "tracking_proposal_reject",
      target: proposalId,
      params: { reason },
      title: action === "ignore" ? "确认忽略跟踪提案" : "确认驳回跟踪提案",
      confirmLabel: action === "ignore" ? "确认忽略" : "确认驳回",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        const updated =
          action === "ignore"
            ? await ignoreTrackingProposal(proposalId, reason, token)
            : await rejectTrackingProposal(proposalId, reason, token);
        return {
          ok: true,
          message: (action === "ignore" ? "已忽略提案：" : "已驳回提案：") + proposalId,
          data: { detail: updated as unknown as Record<string, unknown> },
        };
      },
      onDone: (res) => {
        const updated = res.data?.detail as TrackingProposalDetail | undefined;
        if (updated) setDetail(updated);
        setDecisionAction(null);
        setDecisionReason("");
        onNotice({ tone: "ok", text: res.message ?? "已处理提案" });
        onChanged();
      },
    });
  };

  const editDirty =
    editOpen && detail
      ? !formValuesEqual(
          {
            title: detail.proposal.title,
            summary: detail.proposal.payload.summary || "",
            fields: JSON.stringify(detail.proposal.payload.proposed_fields ?? {}, null, 2),
            from: detail.proposal.effective_from || "",
            to: detail.proposal.effective_to || "",
            review: Boolean(detail.proposal.payload.requires_review),
          },
          {
            title: editTitle,
            summary: editSummary,
            fields: editFields,
            from: editFrom,
            to: editTo,
            review: editReview,
          },
        )
      : false;
  const dirty = editDirty || (decisionAction !== null && decisionReason !== "");

  return (
    <FormSheet
      open={proposalId !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      dirty={dirty}
    >
      <FormSheetContent side="right" size="wide">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">跟踪提案详情 · {detail?.proposal.id ?? ""}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            仅展示结构化发现、证据片段、修订与生命周期事件；不返回原文快照全文。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {detailLoading || (!detail && !detailError) ? (
            <div className="flex items-center gap-2 text-[length:var(--text-section-title)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 读取提案详情…
            </div>
          ) : detailError ? (
            <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{detailError}</p>
          ) : detail ? (
            <>
              <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-[length:var(--text-section-title)]">
                <DetailField label="接入方" value={detail.proposal.provider_id} mono />
                <DetailField label="状态" value={proposalStatusLabel(detail.proposal.status)} />
                <DetailField label="类型 / 级别" value={changeTypeLabel(detail.proposal.change_type) + " · " + changeLevelLabel(detail.proposal.change_level)} />
                <DetailField label="目标操作" value={detail.proposal.target_op || "仅提醒"} mono />
                <DetailField label="生效起" value={formatTime(detail.proposal.effective_from)} />
                <DetailField label="生效止" value={formatTime(detail.proposal.effective_to)} />
                <DetailField label="合并次数" value={String(detail.proposal.merge_count)} />
                <DetailField label="置信度" value={detail.proposal.confidence === null || detail.proposal.confidence === undefined ? "—" : Number(detail.proposal.confidence).toFixed(2)} />
                <DetailField label="分析方式" value={detail.proposal.analysis_mode || "—"} />
                <DetailField label="分析模型 / 提示词" value={(detail.proposal.analysis_model || "—") + " / " + (detail.proposal.prompt_version || "—")} mono />
                <DetailField label="逻辑键" value={detail.proposal.logical_key} mono />
                <DetailField label="首次 / 最近发现" value={formatTime(detail.proposal.first_seen_at) + " / " + formatTime(detail.proposal.last_seen_at)} />
                {detail.proposal.status !== "pending" ? (
                  <>
                    <DetailField label="决定人 / 时间" value={(detail.proposal.decided_by || "—") + " / " + formatTime(detail.proposal.decided_at)} />
                    <DetailField label="决定理由" value={detail.proposal.decision_reason || "—"} />
                    {detail.proposal.applied_change_id ? <DetailField label="变更号" value={detail.proposal.applied_change_id} mono /> : null}
                  </>
                ) : null}
              </dl>
              <div className="space-y-1.5">
                <div className="text-[length:var(--text-table)] text-ink-2">标题与摘要</div>
                <div className="rounded-ctl border border-border/70 bg-white/70 px-3 py-2 text-[length:var(--text-section-title)] leading-relaxed text-ink-2">
                  <div className="font-medium">{detail.proposal.title}</div>
                  <div className="mt-1">{detail.proposal.payload.summary || "—"}</div>
                  {detail.proposal.payload.requires_review ? <div className="mt-1 text-warn">需要人工核对</div> : null}
                </div>
              </div>
              {detail.proposal.status === "pending" ? (
                canActOnProposal(detail.proposal) ? (
                  <div className="space-y-2 rounded-ctl border border-border/70 bg-white/60 px-3 py-2.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[length:var(--text-table)] text-ink-2">提案操作</span>
                      <Button variant="outline" className="ml-auto h-7.5 px-2.5 text-[length:var(--text-table)]" onClick={() => (editOpen ? setEditOpen(false) : startEdit())}>
                        {editOpen ? "收起编辑" : "编辑提案"}
                      </Button>
                      {detail.proposal.target_op && detail.proposal.target_op !== "other" ? (
                        <Button className="h-7.5 bg-primary px-2.5 text-[length:var(--text-table)]" onClick={() => void onPrefill(detail.proposal)}>
                          按提案{detail.proposal.target_op === "endpoint.upsert" ? "预填接入点表单" : "预填发布表单"}
                        </Button>
                      ) : null}
                      <Button
                        variant="ghost"
                        className="h-7.5 px-2 text-[length:var(--text-table)] text-muted-foreground"
                        onClick={() => {
                          setDecisionAction("ignore");
                          setDecisionReason("");
                          setDecisionFieldError(null);
                          setEditOpen(false);
                        }}
                      >
                        忽略
                      </Button>
                      <Button
                        variant="ghost"
                        className="h-7.5 px-2 text-[length:var(--text-table)] text-warn"
                        onClick={() => {
                          setDecisionAction("reject");
                          setDecisionReason("");
                          setDecisionFieldError(null);
                          setEditOpen(false);
                        }}
                      >
                        驳回
                      </Button>
                    </div>
                    {!detail.proposal.effective_from && isPriceProposal(detail.proposal.change_type) ? (
                      <div className="text-[length:var(--text-table)] text-warn">价格类提案缺少生效开始时间：确认前请先编辑补填。</div>
                    ) : null}
                    {editOpen ? (
                      <div className="space-y-2 border-t border-border/60 pt-2.5">
                        <FormField id="proposal-edit-title" label="标题" required error={editFieldErrors.title}>
                          <input
                            id="proposal-edit-title"
                            className="h-8 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)] text-ink-2"
                            value={editTitle}
                            onChange={(e) => setEditTitle(e.target.value)}
                            maxLength={200}
                          />
                        </FormField>
                        <FormField id="proposal-edit-summary" label="摘要">
                          <textarea
                            id="proposal-edit-summary"
                            className="min-h-[56px] w-full rounded-ctl border border-border bg-white px-2 py-1.5 text-[length:var(--text-control)] text-ink-2"
                            value={editSummary}
                            onChange={(e) => setEditSummary(e.target.value)}
                            maxLength={1000}
                          />
                        </FormField>
                        <div className="grid grid-cols-2 gap-2">
                          <FormField id="proposal-edit-from" label="生效起">
                            <DateTimePicker
                              id="proposal-edit-from"
                              value={editFrom}
                              onChange={setEditFrom}
                              placeholder="留空 = 未定"
                              clearable
                            />
                          </FormField>
                          <FormField id="proposal-edit-to" label="生效止（可空）">
                            <DateTimePicker
                              id="proposal-edit-to"
                              value={editTo}
                              onChange={setEditTo}
                              placeholder="留空 = 长期有效"
                              clearable
                            />
                          </FormField>
                        </div>
                        <label className="flex items-center gap-1.5 text-[length:var(--text-table)] text-ink-2">
                          <input type="checkbox" checked={editReview} onChange={(e) => setEditReview(e.target.checked)} /> 仍需人工核对
                        </label>
                        <FormField id="proposal-edit-fields" label="拟改字段（JSON 对象）" required error={editFieldErrors.fields}>
                          <textarea
                            id="proposal-edit-fields"
                            className="min-h-[110px] w-full rounded-ctl border border-border bg-white px-2 py-1.5 font-mono text-[length:var(--text-control)]"
                            value={editFields}
                            onChange={(e) => setEditFields(e.target.value)}
                          />
                        </FormField>
                        {editError ? <div className="text-[length:var(--text-table)] text-warn">{editError}</div> : null}
                        <div className="flex justify-end gap-2">
                          <Button variant="ghost" className="h-7.5 px-2.5 text-[length:var(--text-table)]" onClick={() => setEditOpen(false)}>
                            取消
                          </Button>
                          <Button className="h-7.5 bg-primary px-2.5 text-[length:var(--text-table)]" onClick={() => void saveEdit()} disabled={savingEdit}>
                            {savingEdit ? <Loader2 animated={false} className="mr-1 size-3.5 animate-spin" /> : null} 保存修订
                          </Button>
                        </div>
                      </div>
                    ) : null}
                    {decisionAction ? (
                      <div className="space-y-2 border-t border-border/60 pt-2.5">
                        <div className="text-[length:var(--text-table)] text-ink-2">{decisionAction === "ignore" ? "忽略提案" : "驳回提案"}</div>
                        <FormField id="proposal-decision-reason" label="理由" required error={decisionFieldError}>
                          <textarea
                            id="proposal-decision-reason"
                            className="min-h-[64px] w-full rounded-ctl border border-border bg-white px-2 py-1.5 text-[length:var(--text-control)] text-ink-2"
                            placeholder="理由必填（最长 500 字）"
                            value={decisionReason}
                            onChange={(e) => setDecisionReason(e.target.value)}
                            maxLength={500}
                          />
                        </FormField>
                        <div className="flex justify-end gap-2">
                          <Button variant="ghost" className="h-7.5 px-2.5 text-[length:var(--text-table)]" onClick={() => setDecisionAction(null)}>
                            取消
                          </Button>
                          <Button
                            className={decisionAction === "reject" ? "h-7.5 bg-warn px-2.5 text-[length:var(--text-table)] text-white" : "h-7.5 bg-primary px-2.5 text-[length:var(--text-table)]"}
                            onClick={submitDecision}
                          >
                            {decisionAction === "ignore" ? "确认忽略" : "确认驳回"}
                          </Button>
                        </div>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <div className="rounded-ctl border border-border/70 bg-white/60 px-3 py-2 text-[length:var(--text-table)] text-faint">
                    当前账号没有该类型提案的操作权限（{isPriceProposal(detail.proposal.change_type) ? "需要价格写权限" : "需要配置写权限"}）。
                  </div>
                )
              ) : null}
              <div className="space-y-1.5">
                <div className="text-[length:var(--text-table)] text-ink-2">拟改字段（proposed_fields）</div>
                <pre className="max-h-[220px] overflow-auto rounded-ctl border border-border/70 bg-white/70 p-3 font-mono text-[length:var(--text-mono)] leading-relaxed whitespace-pre-wrap">
                  {JSON.stringify(detail.proposal.payload.proposed_fields ?? {}, null, 2)}
                </pre>
              </div>
              <div className="space-y-1.5">
                <div className="text-[length:var(--text-table)] text-ink-2">证据片段（{detail.evidence.length}）</div>
                {detail.evidence.length === 0 ? (
                  <div className="text-[length:var(--text-table)] text-faint">没有证据片段。</div>
                ) : (
                  detail.evidence.map((item) => (
                    <div key={item.id} className="rounded-ctl border border-border/70 bg-white/70 px-3 py-2 text-[length:var(--text-table)] leading-relaxed">
                      <div className="flex items-center gap-2 text-[length:var(--text-caption)] text-faint">
                        <span className="font-mono">{item.source_id || "—"}</span>
                        <span>{formatTime(item.observed_at)}</span>
                        {item.is_latest ? <span className="rounded-tag bg-primary/10 px-1.5 py-0.5 text-primary">最新</span> : null}
                        {item.snapshot_id ? <span>快照 #{item.snapshot_id}</span> : null}
                      </div>
                      <div className="mt-1 whitespace-pre-wrap text-ink-2">{item.excerpt}</div>
                      {item.url ? <div className="mt-1 truncate font-mono text-[length:var(--text-caption)] text-faint" title={item.url}>{item.url}</div> : null}
                    </div>
                  ))
                )}
              </div>
              <div className="space-y-1.5">
                <div className="text-[length:var(--text-table)] text-ink-2">修订历史（{detail.revisions.length}）</div>
                {detail.revisions.map((item) => (
                  <div key={item.id} className="rounded-ctl border border-border/70 bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
                    <div className="flex items-center gap-2 text-[length:var(--text-caption)] text-faint">
                      <span className="font-mono">r{item.revision}</span>
                      <span title={item.reason}>{revisionReasonLabel(item.reason)}</span>
                      <span>{formatTime(item.created_at)}</span>
                    </div>
                    <div className="mt-1">{item.payload_json.summary || "—"}</div>
                  </div>
                ))}
              </div>
              <div className="space-y-1.5">
                <div className="text-[length:var(--text-table)] text-ink-2">生命周期事件（{detail.events.length}）</div>
                {detail.events.map((item) => (
                  <div key={item.id} className="rounded-ctl border border-border/70 bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
                    <div className="flex items-center gap-2 text-[length:var(--text-caption)] text-faint">
                      <span className="font-mono" title={item.event}>{trackingEventLabel(item.event)}</span>
                      <span>{formatTime(item.ts)}</span>
                      {item.actor_id ? <span>{item.actor_id}</span> : null}
                    </div>
                    <div className="mt-1 font-mono text-[length:var(--text-caption)] text-faint">{JSON.stringify(item.detail_json)}</div>
                  </div>
                ))}
              </div>
            </>
          ) : null}
        </div>
        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel>关闭</FormSheetCancel>
        </SheetFooter>
        <ActionConfirmDialog {...writer.dialogProps} />
      </FormSheetContent>
    </FormSheet>
  );
}

function DetailField({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="min-w-0">
      <dt className="text-[length:var(--text-caption)] text-faint">{label}</dt>
      <dd className={"mt-0.5 break-all text-[length:var(--text-section-title)] text-ink-2 " + (mono ? "font-mono" : "")}>{value}</dd>
    </div>
  );
}
