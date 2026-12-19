import { Label } from "@/components/ui/label";
import { formatPrice } from "@/lib/prices";
import { draftKey, draftReasonLabel, type PricingDraft } from "@/lib/pricingDrafts";
import { cn } from "@/lib/utils";

/** 新建接入方向导第二步：官方计价草案勾选（配置落库后确认，不自动发布；加载中显示提示）。 */
export function WizardPricingDraftsSection({
  pricingDrafts,
  draftsLoading,
  selectedDraftKeys,
  onToggleDraft,
}: {
  pricingDrafts: PricingDraft[];
  draftsLoading: boolean;
  selectedDraftKeys: Set<string>;
  onToggleDraft: (key: string) => void;
}) {
  if (pricingDrafts.length === 0) {
    return draftsLoading ? <p className="text-[length:var(--text-caption)] text-faint">正在匹配官方计价草案…</p> : null;
  }
  return (
    <div data-testid="wizard-pricing-drafts" className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-[length:var(--text-table)] text-ink-2">官方计价草案</Label>
        <span className="text-[length:var(--text-caption)] text-faint">
          {draftsLoading ? "刷新中…" : "配置落库后确认，不会自动发布"}
        </span>
      </div>
      <div className="space-y-1.5">
        {pricingDrafts.map((draft) => {
          const key = draftKey(draft);
          const checked = selectedDraftKeys.has(key);
          return (
            <label
              key={key}
              data-testid="wizard-pricing-draft"
              data-draft-id={draft.draft_id}
              className={cn(
                "flex cursor-pointer items-start gap-2 rounded-ctl border px-2 py-1.5 transition",
                checked ? "border-primary/40 bg-primary/8" : "border-border bg-white/70 hover:bg-white"
              )}
            >
              <input
                type="checkbox"
                aria-label={"纳入官方计价草案 " + draft.draft_id}
                checked={checked}
                onChange={() => onToggleDraft(key)}
                className="mt-0.5 size-3.5 shrink-0 accent-primary"
              />
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-center gap-1.5">
                  <b className="truncate font-mono text-[length:var(--text-mono)] font-medium">{draft.match.model}</b>
                  {draft.needs_review ? (
                    <span className="rounded-[4px] border border-warn/40 bg-warn/8 px-1.5 py-px text-[length:var(--text-caption)] leading-4 text-warn">需核对</span>
                  ) : null}
                </span>
                <span className="mt-0.5 block text-[length:var(--text-caption)] leading-relaxed text-faint">
                  {draft.base_price
                    ? "基础价 " +
                      formatPrice(draft.base_price.fields.input_price_micros, draft.match.currency) +
                      " 输入 / " +
                      formatPrice(draft.base_price.fields.output_price_micros, draft.match.currency) +
                      " 输出"
                    : ""}
                  {draft.base_price && draft.rule ? " · " : ""}
                  {draft.rule ? "含规则草案" : ""}
                  {" · "}
                  {draft.source.label}（抓取于 {draft.source.captured_at}）
                </span>
                {draft.review_reasons.length > 0 ? (
                  <span className="mt-0.5 block text-[length:var(--text-caption)] text-warn">
                    {draft.review_reasons.map((reason) => draftReasonLabel(reason)).join("；")}
                  </span>
                ) : null}
              </span>
            </label>
          );
        })}
      </div>
      <p className="text-[length:var(--text-caption)] text-faint">草案可在配置落库后编辑并预览；价格与规则会走二次认证，不自动发布。</p>
    </div>
  );
}
