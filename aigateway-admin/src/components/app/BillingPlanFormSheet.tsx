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
import { PLAN_JSON_DEFAULTS, prettyPlanJson, type PlanRow } from "@/lib/billingPlans";

import { ITEM_ID_RE, checkEffectiveRange, noteLengthError, parseJsonObjectField } from "@/lib/formValidation";
const JSON_FIELDS: { key: string; label: string; placeholder: string; help: string; rows: number }[] = [
  { key: "price_json", label: "价格 JSON（对象）", placeholder: '{"cycle": "month", "price_micros": 94000000}', help: "cycle(month/quarter/year/one_time) / price_micros / term_prices{month,quarter,year} / buy_get{buy_months,get_months}", rows: 4 },
  { key: "quotas_json", label: "额度池 JSON（对象）", placeholder: '{"pools": [{"id": "5h", "credits": 2000, "window": "5h"}]}', help: "pools[{id,credits,window(5h/week/month/billing_cycle),reset,carry_over,shared}] 与 model_groups[{id,models,pools}]", rows: 5 },
  { key: "credit_charge_json", label: "抵扣规则 JSON（对象）", placeholder: '{"mode": "coefficient", "coefficient": "1", "off_peak_percent": "50"}', help: "mode(api_price/per_call/coefficient) / coefficient / coefficient_cel / off_peak_percent / per_call_credits / unconfirmed", rows: 4 },
  { key: "rate_limits_json", label: "限速配置 JSON（对象）", placeholder: '{"allowed_models": ["glm-5"], "requests_per_5h": 100}', help: "allowed_models / allowed_tools / seats / max_members / requests_per_minute / requests_per_5h", rows: 4 },
  { key: "overage_json", label: "超限配置 JSON（对象）", placeholder: '{"mode": "wait", "wait_for": "5h"}', help: "mode(wait/api_pricing/credit_pack/exempt) / discount_percent / wait_for / credit_packs_allowed", rows: 4 },
  { key: "eligibility_json", label: "资格配置 JSON（对象）", placeholder: '{"key_isolation": "shared"}', help: "key_isolation(shared/isolated) / requires_existing_plan", rows: 4 },
];

/** 订阅套餐版本发布表单（V1.2 WP4）：只产出变更文档 ops，校验与落库由管理面完成。 */
export function BillingPlanFormSheet({
  open,
  onOpenChange,
  entry,
  initial,
  effectiveTimes,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  entry: PlanRow | null;
  /** 提案确认预填（新建模式）：字段可继续修改。 */
  initial?: Record<string, unknown> | null;
  /** 预填生效期（提案确认时带出）；不传保持原有清空行为。 */
  effectiveTimes?: { from?: string | null; to?: string | null };
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [providerId, setProviderId] = useState("");
  const [productLine, setProductLine] = useState("");
  const [name, setName] = useState("");
  const [tier, setTier] = useState("");
  const [currency, setCurrency] = useState("USD");
  const [jsonValues, setJsonValues] = useState<Record<string, string>>({ ...PLAN_JSON_DEFAULTS });
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [effectiveTo, setEffectiveTo] = useState("");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const initialValues = useMemo(() => {
    const source = (entry ?? initial) as unknown as PlanRow | null;
    const next: Record<string, string> = {};
    for (const field of JSON_FIELDS) {
      const raw = source ? (source as unknown as Record<string, Record<string, unknown>>)[field.key] : null;
      next[field.key] = raw != null ? prettyPlanJson(raw) : PLAN_JSON_DEFAULTS[field.key];
    }
    return {
      id: String(source?.id ?? ""),
      providerId: String(source?.provider_id ?? ""),
      productLine: String(source?.product_line ?? ""),
      name: String(source?.name ?? ""),
      tier: String(source?.tier ?? ""),
      currency: source?.currency || "USD",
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
    setProductLine(initialValues.productLine);
    setName(initialValues.name);
    setTier(initialValues.tier);
    setCurrency(initialValues.currency);
    setJsonValues(initialValues.jsonValues);
    setEffectiveFrom(initialValues.effectiveFrom);
    setEffectiveTo(initialValues.effectiveTo);
    setNote(initialValues.note);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, {
    id,
    providerId,
    productLine,
    name,
    tier,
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
      next.id = "套餐编号只能含小写字母、数字、- 和 _，最长 64 个字符";
    }
    const provider = providerId.trim();
    if (provider && !ITEM_ID_RE.test(provider)) {
      next.provider = "服务商编号只能含小写字母、数字、- 和 _，留空表示通用兜底";
    }
    const line = productLine.trim();
    if (!ITEM_ID_RE.test(line)) {
      next.productLine = "产品线必填：只能含小写字母、数字、- 和 _，最长 64 个字符";
    }
    const nameText = name.trim();
    if (!nameText) {
      next.name = "套餐名称必填";
    } else if (Array.from(nameText).length > 128) {
      next.name = "套餐名称最长 128 个字";
    }
    const tierText = tier.trim();
    if (Array.from(tierText).length > 128) {
      next.tier = "档位最长 128 个字";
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
      op: "billing_plan.publish",
      id: itemId,
      provider_id: provider,
      product_line: line,
      name: nameText,
      tier: tierText,
      currency,
      price_json: parsed.price_json,
      quotas_json: parsed.quotas_json,
      credit_charge_json: parsed.credit_charge_json,
      rate_limits_json: parsed.rate_limits_json,
      overage_json: parsed.overage_json,
      eligibility_json: parsed.eligibility_json,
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
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "发布新版本 · " + entry.id : "发布订阅套餐版本"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            按服务商、产品线、币种与生效期维护订阅套餐：价格与周期 / 期限价 / 买赠、额度池与模型分组、抵扣规则、限速与席位、超限路径与密钥隔离；改配置即新版本，旧版本保留，生效期不能重叠。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="plan-id"
            label="套餐条目编号"
            required
            error={fieldErrors.id}
            help={editing ? "编号与范围（服务商 / 产品线 / 币种）建好后不可改：改配置只追加版本。" : "小写字母、数字、- 和 _，最长 64 字节；建好后不可改。"}
          >
            <Input
              id="plan-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="glm-coding-lite"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="plan-provider" label="服务商编号（可空）" error={fieldErrors.provider}>
              <Input
                id="plan-provider"
                value={providerId}
                onChange={(e) => setProviderId(e.target.value)}
                disabled={editing}
                placeholder="留空 = 通用"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="plan-product-line" label="产品线" required error={fieldErrors.productLine}>
              <Input
                id="plan-product-line"
                value={productLine}
                onChange={(e) => setProductLine(e.target.value)}
                disabled={editing}
                placeholder="glm_coding"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          </div>

          <div className="grid grid-cols-3 gap-3">
            <FormField id="plan-name" label="套餐名称" required error={fieldErrors.name}>
              <Input
                id="plan-name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="GLM Coding Plan Lite"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="plan-tier" label="档位（可空）" error={fieldErrors.tier}>
              <Input
                id="plan-tier"
                value={tier}
                onChange={(e) => setTier(e.target.value)}
                placeholder="lite"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="plan-currency" label="币种">
              <Select value={currency} onValueChange={setCurrency} disabled={editing}>
                <SelectTrigger id="plan-currency" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="USD">USD 美元</SelectItem>
                  <SelectItem value="CNY">CNY 人民币</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          {JSON_FIELDS.map((field) => (
            <FormField
              key={field.key}
              id={"plan-" + field.key}
              label={field.label}
              required
              error={fieldErrors[field.key]}
              help={field.help}
            >
              <Textarea
                id={"plan-" + field.key}
                value={jsonValues[field.key] ?? "{}"}
                onChange={(e) => setJsonValues((current) => ({ ...current, [field.key]: e.target.value }))}
                rows={field.rows}
                spellCheck={false}
                placeholder={field.placeholder}
                className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
              />
            </FormField>
          ))}

          <div className="grid grid-cols-2 gap-3">
            <FormField id="plan-effective-from" label="生效起" required error={fieldErrors.effectiveFrom} help="按本地时区选择；生效后旧版本会在该时刻自动关闭。">
              <DateTimePicker id="plan-effective-from" value={effectiveFrom} onChange={setEffectiveFrom} placeholder="选择生效起" />
            </FormField>
            <FormField id="plan-effective-to" label="生效止（可选）" error={fieldErrors.effectiveTo} help="留空 = 长期有效。">
              <DateTimePicker id="plan-effective-to" value={effectiveTo} onChange={setEffectiveTo} placeholder="留空 = 长期有效" clearable />
            </FormField>
          </div>
          <p className="text-[length:var(--text-caption)] text-faint">生效期左闭右开、不允许重叠；新版本起点必须晚于同一条目最近版本起点，上一开放版本会在此刻自动关闭。</p>

          <FormField id="plan-note" label="变更说明（可选）" error={fieldErrors.note}>
            <Input
              id="plan-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="依据哪个官方价目表 / 调价原因"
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
