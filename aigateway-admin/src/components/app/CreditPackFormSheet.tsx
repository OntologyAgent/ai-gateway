import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { Textarea } from "@/components/ui/textarea";
import {
  PACK_JSON_DEFAULTS,
  PACK_KIND_OPTIONS,
  prettyPackJson,
  type PackRow,
} from "@/lib/creditPacks";

import { ITEM_ID_RE, checkEffectiveRange, noteLengthError, parseJsonObjectField } from "@/lib/formValidation";
const JSON_FIELDS: { key: string; label: string; placeholder: string; help: string }[] = [
  { key: "price_json", label: "价格 JSON（对象）", placeholder: '{"price_micros": 0}', help: "price_micros（1e-6 原币）；api_price 模式由购买金额决定" },
  { key: "credits_json", label: "面额 JSON（对象）", placeholder: '{"mode": "fixed", "credits": 10000}', help: "fixed 需要 credits；api_price 按支付金额 1:1 折算；非 pack 类型只能用 api_price" },
  { key: "validity_json", label: "有效期 JSON（对象）", placeholder: '{"never_expires": true} 或 {"months": 2}', help: "never_expires: true 或 days / months 二选一；月按 UTC 日历月" },
  { key: "limits_json", label: "购买限制 JSON（对象）", placeholder: '{"max_purchases_per_month": 3}', help: "min_amount_micros / max_amount_micros / daily_amount_limit_micros / balance_cap_micros / max_purchases_per_day / max_purchases_per_month" },
  { key: "eligibility_json", label: "资格 JSON（对象）", placeholder: '{"requires_active_plan": true}', help: "requires_active_plan / usable_only_with_active_plan" },
  { key: "application_json", label: "应用 JSON（对象）", placeholder: '{"priority": 0, "exempt_overage": false}', help: "priority / exempt_overage / auto_deduct" },
  { key: "refund_json", label: "退款 JSON（对象）", placeholder: '{"refundable": false}', help: "refundable / unused_only / before_expiry_only" },
];

/** 积分包版本发布表单（V1.2 WP3）：只产出变更文档 ops，校验与落库由管理面完成。 */
export function CreditPackFormSheet({
  open,
  onOpenChange,
  entry,
  initial,
  effectiveTimes,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  entry: PackRow | null;
  /** 提案确认预填（新建模式）：字段可继续修改。 */
  initial?: Record<string, unknown> | null;
  /** 预填生效期（提案确认时带出）；不传保持原有清空行为。 */
  effectiveTimes?: { from?: string | null; to?: string | null };
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [providerId, setProviderId] = useState("");
  const [kind, setKind] = useState("pack");
  const [name, setName] = useState("");
  const [currency, setCurrency] = useState("CNY");
  const [jsonValues, setJsonValues] = useState<Record<string, string>>({ ...PACK_JSON_DEFAULTS });
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [effectiveTo, setEffectiveTo] = useState("");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const initialValues = useMemo(() => {
    const source = (entry ?? initial) as unknown as PackRow | null;
    const next: Record<string, string> = {};
    for (const field of JSON_FIELDS) {
      const raw = source ? (source as unknown as Record<string, Record<string, unknown>>)[field.key] : null;
      next[field.key] = raw != null ? prettyPackJson(raw) : PACK_JSON_DEFAULTS[field.key];
    }
    return {
      id: String(source?.id ?? ""),
      providerId: String(source?.provider_id ?? ""),
      kind: source?.kind || "pack",
      name: String(source?.name ?? ""),
      currency: source?.currency || "CNY",
      jsonValues: next,
      effectiveFrom: effectiveTimes?.from ?? "",
      effectiveTo: effectiveTimes?.to ?? "",
      note: String(source?.note ?? ""),
    };
  }, [entry, initial, effectiveTimes?.from, effectiveTimes?.to]);

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setProviderId(initialValues.providerId);
    setKind(initialValues.kind);
    setName(initialValues.name);
    setCurrency(initialValues.currency);
    setJsonValues(initialValues.jsonValues);
    setEffectiveFrom(initialValues.effectiveFrom);
    setEffectiveTo(initialValues.effectiveTo);
    setNote(initialValues.note);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, {
    id,
    providerId,
    kind,
    name,
    currency,
    jsonValues,
    effectiveFrom,
    effectiveTo,
    note,
  });

  const editing = entry !== null;

  const submit = () => {
    const next: Record<string, string> = {};
    const itemId = id.trim();
    if (!ITEM_ID_RE.test(itemId)) {
      next.id = "积分包编号只能含小写字母、数字、- 和 _，最长 64 个字符";
    }
    const provider = providerId.trim();
    if (provider && !ITEM_ID_RE.test(provider)) {
      next.provider = "服务商编号只能含小写字母、数字、- 和 _，留空表示通用兜底";
    }
    const nameText = name.trim();
    if (!nameText) {
      next.name = "名称必填";
    } else if (Array.from(nameText).length > 128) {
      next.name = "名称最长 128 个字";
    }
    const { from, to, errors: rangeErrors } = checkEffectiveRange(effectiveFrom, effectiveTo);
    if (rangeErrors.effectiveFrom) next.effectiveFrom = rangeErrors.effectiveFrom;
    if (rangeErrors.effectiveTo) next.effectiveTo = rangeErrors.effectiveTo;
    const noteErr = noteLengthError(note);
    if (noteErr) next.note = noteErr;
    const parsed: Record<string, Record<string, unknown>> = {};
    for (const field of JSON_FIELDS) {
      const result = parseJsonObjectField(jsonValues[field.key] || "{}", field.label);
      if (!result.ok) {
        next[field.key] = result.error;
        continue;
      }
      parsed[field.key] = result.value;
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    const op: Record<string, unknown> = {
      op: "credit_pack.publish",
      id: itemId,
      provider_id: provider,
      kind,
      name: nameText,
      currency,
      price_json: parsed.price_json,
      credits_json: parsed.credits_json,
      validity_json: parsed.validity_json,
      limits_json: parsed.limits_json,
      eligibility_json: parsed.eligibility_json,
      application_json: parsed.application_json,
      refund_json: parsed.refund_json,
      effective_from: from,
    };
    if (to) op.effective_to = to;
    if (note.trim()) op.note = note.trim();
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="wide">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "发布新版本 · " + entry.id : "发布积分包版本"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            按服务商、类型、币种与生效期维护积分包 / 充值余额 / 额外用量目录：面额或按接口价折算、有效期、购买限制、资格、应用与退款规则；改配置即新版本，旧版本保留，生效期不能重叠。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="pack-id"
            label="积分包条目编号"
            required
            error={fieldErrors.id}
            help={editing ? "编号与范围（服务商 / 类型 / 币种）建好后不可改：改配置只追加版本。" : "小写字母、数字、- 和 _，最长 64 字节；建好后不可改。"}
          >
            <Input
              id="pack-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="glm-booster-10000"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="pack-provider" label="服务商编号（可空）" error={fieldErrors.provider}>
              <Input
                id="pack-provider"
                value={providerId}
                onChange={(e) => setProviderId(e.target.value)}
                disabled={editing}
                placeholder="留空 = 通用"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="pack-currency" label="币种">
              <Select value={currency} onValueChange={setCurrency} disabled={editing}>
                <SelectTrigger id="pack-currency" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="USD">USD 美元</SelectItem>
                  <SelectItem value="CNY">CNY 人民币</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <FormField id="pack-name" label="名称" required error={fieldErrors.name}>
            <Input
              id="pack-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="GLM 加油包 10,000 积分"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="pack-kind" label="类型">
            <Select value={kind} onValueChange={setKind} disabled={editing}>
              <SelectTrigger id="pack-kind" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {PACK_KIND_OPTIONS.map((option) => (
                  <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          {JSON_FIELDS.map((field) => (
            <FormField
              key={field.key}
              id={"pack-" + field.key}
              label={field.label}
              required
              error={fieldErrors[field.key]}
              help={field.help}
            >
              <Textarea
                id={"pack-" + field.key}
                value={jsonValues[field.key] ?? "{}"}
                onChange={(e) => setJsonValues((current) => ({ ...current, [field.key]: e.target.value }))}
                rows={field.key === "credits_json" || field.key === "validity_json" || field.key === "limits_json" ? 5 : 4}
                spellCheck={false}
                placeholder={field.placeholder}
                className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
              />
            </FormField>
          ))}

          <div className="grid grid-cols-2 gap-3">
            <FormField id="pack-effective-from" label="生效起" required error={fieldErrors.effectiveFrom} help="按本地时区选择；生效后旧版本会在该时刻自动关闭。">
              <DateTimePicker id="pack-effective-from" value={effectiveFrom} onChange={setEffectiveFrom} placeholder="选择生效起" />
            </FormField>
            <FormField id="pack-effective-to" label="生效止（可选）" error={fieldErrors.effectiveTo} help="留空 = 长期有效。">
              <DateTimePicker id="pack-effective-to" value={effectiveTo} onChange={setEffectiveTo} placeholder="留空 = 长期有效" clearable />
            </FormField>
          </div>
          <p className="text-[length:var(--text-caption)] text-faint">生效期左闭右开、不允许重叠；新版本起点必须晚于同一条目最近版本起点，上一开放版本会在此刻自动关闭。</p>

          <FormField id="pack-note" label="变更说明（可选）" error={fieldErrors.note}>
            <Input
              id="pack-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="依据哪个官方价目表 / 活动说明"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit}>预览变更</Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
