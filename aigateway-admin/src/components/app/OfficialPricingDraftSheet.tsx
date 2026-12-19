import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { Textarea } from "@/components/ui/textarea";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useCan } from "@/lib/permissions";
import { formatPrice, nativeFormatLabel } from "@/lib/prices";
import { pricingModelTypeLabel } from "@/lib/rules";
import {
  draftKey,
  draftModeLabel,
  draftReasonLabel,
  type PriceDraft,
  type PricingDraft,
  type RuleDraft,
} from "@/lib/pricingDrafts";
import { checkEffectiveRange, noteLengthError, parseJsonObjectField } from "@/lib/formValidation";

type PriceFormState = {
  input: string;
  output: string;
  cacheRead: string;
  cacheWrite: string;
  effectiveFrom: string;
  effectiveTo: string;
  note: string;
};

type RuleFormState = {
  ruleJson: string;
  effectiveFrom: string;
  effectiveTo: string;
  note: string;
};

type DraftFormState = {
  included: boolean;
  price: PriceFormState | null;
  rule: RuleFormState | null;
};

const MAX_MICROS = 1_000_000_000;

function initForms(drafts: PricingDraft[]): Record<string, DraftFormState> {
  const next: Record<string, DraftFormState> = {};
  for (const draft of drafts) {
    const price = draft.base_price;
    const rule = draft.rule;
    next[draftKey(draft)] = {
      included: true,
      price: price
        ? {
            input: String(price.fields.input_price_micros ?? ""),
            output: String(price.fields.output_price_micros ?? ""),
            cacheRead: String(price.fields.cache_read_price_micros ?? ""),
            cacheWrite: price.fields.cache_write_price_micros === null ? "" : String(price.fields.cache_write_price_micros),
            effectiveFrom: price.fields.effective_from ?? "",
            effectiveTo: price.fields.effective_to ?? "",
            note: price.fields.note ?? "",
          }
        : null,
      rule: rule
        ? {
            ruleJson: JSON.stringify(rule.fields.rule_json, null, 2),
            effectiveFrom: rule.fields.effective_from ?? "",
            effectiveTo: rule.fields.effective_to ?? "",
            note: rule.fields.note ?? "",
          }
        : null,
    };
  }
  return next;
}

type DraftField = "input" | "output" | "cacheRead" | "cacheWrite" | "effectiveFrom" | "effectiveTo" | "note" | "ruleJson";

/** 带字段定位的校验错误：message 仍给底部错误条，字段位置把错误挂到对应输入框。 */
class DraftFieldError extends Error {
  draftKey: string;
  field: DraftField;
  constructor(draftKey: string, field: DraftField, message: string) {
    super(message);
    this.draftKey = draftKey;
    this.field = field;
  }
}

function parseMicros(draftKey: string, field: DraftField, raw: string, label: string, required: boolean): number | null {
  const text = raw.trim();
  if (!text) {
    if (required) throw new DraftFieldError(draftKey, field, label + "必填");
    return null;
  }
  if (!/^\d+$/.test(text)) {
    throw new DraftFieldError(draftKey, field, label + " 要是非负整数（1e-6 原币 / 百万 token）");
  }
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value > MAX_MICROS) {
    throw new DraftFieldError(draftKey, field, label + " 超出范围（0–" + MAX_MICROS + "）");
  }
  return value;
}

function parseTimes(draftKey: string, rawFrom: string, rawTo: string): { from: string; to: string } {
  const { from, to, errors } = checkEffectiveRange(rawFrom, rawTo);
  if (errors.effectiveFrom) throw new DraftFieldError(draftKey, "effectiveFrom", errors.effectiveFrom);
  if (errors.effectiveTo) throw new DraftFieldError(draftKey, "effectiveTo", errors.effectiveTo);
  return { from, to };
}

function parseNote(draftKey: string, raw: string): string {
  const note = raw.trim();
  const error = noteLengthError(note);
  if (error) throw new DraftFieldError(draftKey, "note", error);
  return note;
}

function priceOps(price: PriceDraft, form: PriceFormState, prefix: string, key: string): Record<string, unknown>[] {
  const inputMicros = parseMicros(key, "input", form.input, prefix + "输入单价", true);
  const outputMicros = parseMicros(key, "output", form.output, prefix + "输出单价", true);
  const cacheReadMicros = parseMicros(key, "cacheRead", form.cacheRead, prefix + "缓存读取单价", true);
  const cacheWriteMicros = parseMicros(key, "cacheWrite", form.cacheWrite, prefix + "缓存写入单价", false);
  const times = parseTimes(key, form.effectiveFrom, form.effectiveTo);
  const note = parseNote(key, form.note);
  const op: Record<string, unknown> = {
    op: "price.publish",
    id: price.fields.id,
    provider_id: price.fields.provider_id,
    model: price.fields.model,
    native_format: price.fields.native_format,
    currency: price.fields.currency,
    input_price_micros: inputMicros,
    output_price_micros: outputMicros,
    cache_read_price_micros: cacheReadMicros,
    effective_from: times.from,
  };
  if (cacheWriteMicros !== null) op.cache_write_price_micros = cacheWriteMicros;
  if (times.to) op.effective_to = times.to;
  if (note) op.note = note;
  return [op];
}

function ruleOps(rule: RuleDraft, form: RuleFormState, prefix: string, key: string): Record<string, unknown>[] {
  const text = form.ruleJson.trim();
  if (!text) throw new DraftFieldError(key, "ruleJson", prefix + "规则 JSON 必填");
  const parsedJson = parseJsonObjectField(text, prefix + "规则 JSON");
  if (!parsedJson.ok) throw new DraftFieldError(key, "ruleJson", parsedJson.error);
  const parsed = parsedJson.value;
  const times = parseTimes(key, form.effectiveFrom, form.effectiveTo);
  const note = parseNote(key, form.note);
  const op: Record<string, unknown> = {
    op: "price_rule.publish",
    id: rule.fields.id,
    provider_id: rule.fields.provider_id,
    model: rule.fields.model,
    native_format: rule.fields.native_format,
    currency: rule.fields.currency,
    effective_from: times.from,
    pricing_model_type: rule.fields.pricing_model_type,
    rule_json: parsed,
  };
  if (rule.fields.base_price_id) op.base_price_id = rule.fields.base_price_id;
  if (times.to) op.effective_to = times.to;
  if (note) op.note = note;
  return [op];
}

/** 把所选草案拼成价格类变更文档：每个草案先基础价、后规则，确保同文档内可引用基础价。 */
export function buildDraftOps(drafts: PricingDraft[], forms: Record<string, DraftFormState>): { ops: Record<string, unknown>[]; count: number } {
  const ops: Record<string, unknown>[] = [];
  let count = 0;
  for (const draft of drafts) {
    const key = draftKey(draft);
    const form = forms[key];
    if (!form?.included) continue;
    count += 1;
    const prefix = draft.match.model + "：";
    if (draft.base_price && form.price) {
      ops.push(...priceOps(draft.base_price, form.price, prefix, key));
    }
    if (draft.rule && form.rule) {
      ops.push(...ruleOps(draft.rule, form.rule, prefix, key));
    }
  }
  if (count === 0 || ops.length === 0) throw new Error("至少勾选一项官方计价草案");
  return { ops, count };
}

/** 官方计价草案面板（V1.2 WP5D-1）：编辑 → 预览 → 既有确认框（价格类二次认证）→ 落库。 */
export function OfficialPricingDraftSheet({
  open,
  onOpenChange,
  drafts,
  onApplied,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  drafts: PricingDraft[];
  onApplied?: () => void;
}) {
  const can = useCan();
  const canWritePrice = can("price.write");
  const [forms, setForms] = useState<Record<string, DraftFormState>>({});
  const [error, setError] = useState<string | null>(null);
  const [fieldError, setFieldError] = useState<{ key: string; field: DraftField; message: string } | null>(null);
  const [pending, setPending] = useState<{ title: string; ops: Record<string, unknown>[]; proposalId?: string } | null>(null);

  const initialForms = useMemo(() => initForms(drafts), [drafts]);

  useEffect(() => {
    if (!open) return;
    setForms(initialForms);
    setError(null);
    setFieldError(null);
  }, [open, initialForms]);

  const dirty = isFormDirty(open, initialForms, forms);

  const patchPrice = (key: string, patch: Partial<PriceFormState>) => {
    setForms((prev) => {
      const current = prev[key];
      if (!current?.price) return prev;
      return { ...prev, [key]: { ...current, price: { ...current.price, ...patch } } };
    });
  };

  const patchRule = (key: string, patch: Partial<RuleFormState>) => {
    setForms((prev) => {
      const current = prev[key];
      if (!current?.rule) return prev;
      return { ...prev, [key]: { ...current, rule: { ...current.rule, ...patch } } };
    });
  };

  const submit = () => {
    if (!canWritePrice) return;
    try {
      const includedDrafts = drafts.filter((draft) => forms[draftKey(draft)]?.included);
      const proposalDrafts = includedDrafts.filter(
        (draft) => draft.source.kind === "tracking_proposal" && draft.source.proposal_id
      );
      if (proposalDrafts.length > 0 && includedDrafts.length > 1) {
        throw new Error("含跟踪提案的草案需单独确认，不能与其它草案一起提交");
      }
      const { ops, count } = buildDraftOps(drafts, forms);
      setError(null);
      setFieldError(null);
      setPending({
        title: "官方计价草案（" + count + " 项）",
        ops,
        proposalId: proposalDrafts[0]?.source.proposal_id,
      });
      onOpenChange(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "草案校验未通过");
      setFieldError(e instanceof DraftFieldError ? { key: e.draftKey, field: e.field, message: e.message } : null);
    }
  };

  return (
    <>
      <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
        <FormSheetContent side="right" size="wide">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">官方计价草案</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              来自官方价目表的可编辑草案；不会自动发布。确认前可修改费率、生效期与规则 JSON，预览后仍需二次认证。
            </SheetDescription>
          </SheetHeader>

          <div data-testid="official-pricing-draft-sheet" className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            {drafts.length === 0 ? (
              <p className="rounded-ctl border border-border bg-white/70 px-3 py-6 text-center text-[length:var(--text-section-title)] text-muted-foreground">
                没有匹配到官方计价模板。
              </p>
            ) : null}
            {drafts.map((draft, index) => {
              const key = draftKey(draft);
              const form = forms[key];
              if (!form) return null;
              const price = draft.base_price;
              const rule = draft.rule;
              // 字段级错误挂在对应输入框下方，文案去掉「模型：」前缀，避免卡片内重复
              const fieldErrorFor = (field: DraftField): string | undefined => {
                if (!fieldError || fieldError.key !== key || fieldError.field !== field) return undefined;
                const prefix = draft.match.model + "：";
                return fieldError.message.startsWith(prefix) ? fieldError.message.slice(prefix.length) : fieldError.message;
              };
              return (
                <section
                  key={key}
                  data-testid="official-pricing-draft-card"
                  data-draft-id={draft.draft_id}
                  className="space-y-2.5 rounded-ctl border border-border bg-white/70 p-3"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <b className="font-mono text-[length:var(--text-section-title)]">{draft.match.model}</b>
                        <span className="rounded-[5px] border border-border/70 bg-white px-1.5 py-px text-[length:var(--text-caption)] text-ink-2">
                          {nativeFormatLabel(draft.match.native_format)} · {draft.match.currency}
                        </span>
                        {draft.needs_review ? (
                          <span className="rounded-[5px] border border-warn/40 bg-warn/8 px-1.5 py-px text-[length:var(--text-caption)] text-warn">需核对</span>
                        ) : null}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[length:var(--text-caption)] text-faint">
                        {draft.source.kind === "tracking_proposal" ? (
                          <span className="rounded-[4px] border border-primary/30 bg-primary/8 px-1.5 py-px text-primary">
                            上游跟踪提案
                          </span>
                        ) : null}
                        {/^https?:\/\//.test(draft.source.url) ? (
                          <a
                            href={draft.source.url}
                            target="_blank"
                            rel="noreferrer"
                            className="max-w-[260px] truncate text-primary hover:underline"
                          >
                            {draft.source.label}
                          </a>
                        ) : (
                          <span className="max-w-[260px] truncate text-ink-2">{draft.source.label}</span>
                        )}
                        {draft.source.kind === "tracking_proposal" ? (
                          <>
                            <span>
                              提案 <span className="font-mono">{draft.source.proposal_id || "—"}</span>
                            </span>
                            <span>最近观察 {draft.source.captured_at || "—"}</span>
                          </>
                        ) : (
                          <>
                            <span>抓取于 {draft.source.captured_at}</span>
                            <span>模板 {draft.source.template_version}</span>
                          </>
                        )}
                      </div>
                      {draft.source.kind === "tracking_proposal" && (draft.evidence?.length ?? 0) > 0 ? (
                        <div
                          data-testid="draft-proposal-evidence"
                          className="rounded-ctl border border-border/70 bg-white/60 px-2.5 py-1.5 text-[length:var(--text-caption)] leading-relaxed text-ink-2"
                        >
                          <div className="text-[length:var(--text-table)] text-muted-foreground">提案证据</div>
                          <ul className="mt-0.5 space-y-0.5 pl-3.5">
                            {(draft.evidence ?? []).map((item, evidenceIndex) => (
                              <li key={evidenceIndex} className="list-disc">
                                {item.excerpt}
                                {item.observed_at ? <span className="ml-1 text-faint">（{item.observed_at}）</span> : null}
                              </li>
                            ))}
                          </ul>
                        </div>
                      ) : null}
                    </div>
                    <label className="flex shrink-0 items-center gap-1.5 text-[length:var(--text-table)] text-ink-2">
                      <input
                        type="checkbox"
                        data-testid="draft-include"
                        checked={form.included}
                        onChange={(event) => setForms((prev) => ({ ...prev, [key]: { ...prev[key], included: event.target.checked } }))}
                        className="size-3.5 accent-primary"
                      />
                      纳入本次发布
                    </label>
                  </div>

                  {draft.needs_review ? (
                    <div className="rounded-ctl border border-warn/30 bg-warn/8 px-2.5 py-1.5 text-[length:var(--text-table)] leading-relaxed text-warn">
                      {draft.review_reasons.map((reason) => (
                        <div key={reason}>· {draftReasonLabel(reason)}</div>
                      ))}
                      {draft.unmodeled_terms.length > 0 && draft.review_reasons.length === 0 ? (
                        <div>· 含未建模条款，请核对后再发布</div>
                      ) : null}
                    </div>
                  ) : null}

                  {draft.unmodeled_terms.length > 0 ? (
                    <details className="rounded-ctl border border-border/70 bg-white/60 px-2.5 py-1.5 text-[length:var(--text-caption)] leading-relaxed text-ink-2">
                      <summary className="cursor-pointer select-none text-[length:var(--text-table)] text-muted-foreground">
                        未建模条款（{draft.unmodeled_terms.length} 条）
                      </summary>
                      <ul className="mt-1 space-y-0.5 pl-3.5">
                        {draft.unmodeled_terms.map((term, termIndex) => (
                          <li key={termIndex} className="list-disc">
                            {term}
                          </li>
                        ))}
                      </ul>
                    </details>
                  ) : null}

                  {price && form.price ? (
                    <div className="space-y-2 rounded-ctl border border-border/70 bg-white/60 p-2.5">
                      <div className="flex flex-wrap items-baseline justify-between gap-2">
                        <div className="text-[length:var(--text-section-title)] font-medium">
                          基础价草案
                          <span className="ml-1.5 rounded-[5px] border border-border/70 bg-white px-1.5 py-px font-mono text-[length:var(--text-caption)] text-ink-2">
                            {draftModeLabel(price)}
                          </span>
                        </div>
                        <span className="font-mono text-[length:var(--text-caption)] text-faint">{price.entry_id}</span>
                      </div>
                      <p className="text-[length:var(--text-caption)] text-faint">
                        {price.fields.provider_id} / {price.fields.model} / {nativeFormatLabel(price.fields.native_format)} / {price.fields.currency}
                        {"　"}输入 {formatPrice(price.fields.input_price_micros, price.fields.currency)} · 输出 {formatPrice(price.fields.output_price_micros, price.fields.currency)}
                      </p>
                      <div className="grid grid-cols-4 gap-2">
                        <FormField id={"draft-price-input-" + index} label="输入单价" required error={fieldErrorFor("input")}>
                          <Input
                            id={"draft-price-input-" + index}
                            value={form.price.input}
                            onChange={(event) => patchPrice(key, { input: event.target.value })}
                            inputMode="numeric"
                            className="h-8 rounded-ctl font-mono text-[length:var(--text-control)]"
                          />
                        </FormField>
                        <FormField id={"draft-price-output-" + index} label="输出单价" required error={fieldErrorFor("output")}>
                          <Input
                            id={"draft-price-output-" + index}
                            value={form.price.output}
                            onChange={(event) => patchPrice(key, { output: event.target.value })}
                            inputMode="numeric"
                            className="h-8 rounded-ctl font-mono text-[length:var(--text-control)]"
                          />
                        </FormField>
                        <FormField id={"draft-price-cache-read-" + index} label="缓存读取" required error={fieldErrorFor("cacheRead")}>
                          <Input
                            id={"draft-price-cache-read-" + index}
                            value={form.price.cacheRead}
                            onChange={(event) => patchPrice(key, { cacheRead: event.target.value })}
                            inputMode="numeric"
                            className="h-8 rounded-ctl font-mono text-[length:var(--text-control)]"
                          />
                        </FormField>
                        <FormField id={"draft-price-cache-write-" + index} label="缓存写入（可空）" error={fieldErrorFor("cacheWrite")}>
                          <Input
                            id={"draft-price-cache-write-" + index}
                            value={form.price.cacheWrite}
                            onChange={(event) => patchPrice(key, { cacheWrite: event.target.value })}
                            inputMode="numeric"
                            placeholder="留空 = 未单独定价"
                            className="h-8 rounded-ctl font-mono text-[length:var(--text-control)]"
                          />
                        </FormField>
                      </div>
                      <p className="text-[length:var(--text-caption)] text-faint">单位：1e-6 原币 / 百万 token（$0.30/1M = 300000）。</p>
                      <div className="grid grid-cols-2 gap-2">
                        <FormField id={"draft-price-from-" + index} label="生效起（默认现在）" required error={fieldErrorFor("effectiveFrom")} help="官方按量定价未标生效日：默认按当前时刻立即生效，可调整。">
                          <DateTimePicker
                            id={"draft-price-from-" + index}
                            value={form.price.effectiveFrom}
                            onChange={(value) => patchPrice(key, { effectiveFrom: value })}
                            placeholder="选择生效起"
                          />
                        </FormField>
                        <FormField id={"draft-price-to-" + index} label="生效止（可选）" error={fieldErrorFor("effectiveTo")}>
                          <DateTimePicker
                            id={"draft-price-to-" + index}
                            value={form.price.effectiveTo}
                            onChange={(value) => patchPrice(key, { effectiveTo: value })}
                            placeholder="留空 = 长期有效"
                            clearable
                          />
                        </FormField>
                      </div>
                      <FormField id={"draft-price-note-" + index} label="变更说明（可选）" error={fieldErrorFor("note")}>
                        <Input
                          id={"draft-price-note-" + index}
                          value={form.price.note}
                          onChange={(event) => patchPrice(key, { note: event.target.value })}
                          placeholder="依据哪个官方价目表 / 来源"
                          className="h-8 rounded-ctl text-[length:var(--text-control)]"
                        />
                      </FormField>
                    </div>
                  ) : null}

                  {rule && form.rule ? (
                    <div className="space-y-2 rounded-ctl border border-border/70 bg-white/60 p-2.5">
                      <div className="flex flex-wrap items-baseline justify-between gap-2">
                        <div className="text-[length:var(--text-section-title)] font-medium">
                          规则集草案
                          <span className="ml-1.5 rounded-[5px] border border-border/70 bg-white px-1.5 py-px font-mono text-[length:var(--text-caption)] text-ink-2">
                            {draftModeLabel(rule)}
                          </span>
                        </div>
                        <span className="font-mono text-[length:var(--text-caption)] text-faint">{rule.entry_id}</span>
                      </div>
                      <p className="text-[length:var(--text-caption)] text-faint">
                        定价模型类型：{pricingModelTypeLabel(rule.fields.pricing_model_type)} · 基础价格：
                        <span className="font-mono">{rule.fields.base_price_id || "—"}</span>
                      </p>
                      <FormField id={"draft-rule-json-" + index} label="规则 JSON（对象）" required error={fieldErrorFor("ruleJson")}>
                        <Textarea
                          id={"draft-rule-json-" + index}
                          value={form.rule.ruleJson}
                          onChange={(event) => patchRule(key, { ruleJson: event.target.value })}
                          rows={9}
                          spellCheck={false}
                          className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
                        />
                      </FormField>
                      <div className="grid grid-cols-2 gap-2">
                        <FormField id={"draft-rule-from-" + index} label="生效起（默认现在）" required error={fieldErrorFor("effectiveFrom")} help="官方按量定价未标生效日：默认按当前时刻立即生效，可调整。">
                          <DateTimePicker
                            id={"draft-rule-from-" + index}
                            value={form.rule.effectiveFrom}
                            onChange={(value) => patchRule(key, { effectiveFrom: value })}
                            placeholder="选择生效起"
                          />
                        </FormField>
                        <FormField id={"draft-rule-to-" + index} label="生效止（可选）" error={fieldErrorFor("effectiveTo")}>
                          <DateTimePicker
                            id={"draft-rule-to-" + index}
                            value={form.rule.effectiveTo}
                            onChange={(value) => patchRule(key, { effectiveTo: value })}
                            placeholder="留空 = 长期有效"
                            clearable
                          />
                        </FormField>
                      </div>
                      <FormField id={"draft-rule-note-" + index} label="变更说明（可选）" error={fieldErrorFor("note")}>
                        <Input
                          id={"draft-rule-note-" + index}
                          value={form.rule.note}
                          onChange={(event) => patchRule(key, { note: event.target.value })}
                          placeholder="规则依据 / 峰时或非峰时说明"
                          className="h-8 rounded-ctl text-[length:var(--text-control)]"
                        />
                      </FormField>
                    </div>
                  ) : null}
                </section>
              );
            })}

            {error ? (
              <p data-testid="draft-error" className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
                {error}
              </p>
            ) : null}
          </div>

          <SheetFooter className="flex-row items-center justify-end gap-2 border-t border-border px-5 py-3.5">
            {canWritePrice ? null : <span className="text-[length:var(--text-table)] text-faint">需要价格写权限（price.write）才能确认发布</span>}
            <FormSheetCancel />
            {canWritePrice ? (
              <Button data-testid="draft-preview" className="h-8.5 bg-primary" onClick={submit} disabled={drafts.length === 0}>
                预览变更
              </Button>
            ) : null}
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      {pending ? (
        <PlanApplyDialog
          open={pending !== null}
          onOpenChange={(open) => {
            if (!open) setPending(null);
          }}
          title={pending.title}
          ops={pending.ops}
          proposalId={pending.proposalId}
          onApplied={() => {
            onApplied?.();
          }}
        />
      ) : null}
    </>
  );
}
