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
  CHARGE_TO_OPTIONS,
  FEE_BASIS_OPTIONS,
  FEE_TYPE_OPTIONS,
  defaultFeeConditionJson,
  defaultFeeEffectJson,
  prettyFeeJson,
  type FeeRow,
} from "@/lib/pricingFees";

import { ITEM_ID_RE, checkEffectiveRange, noteLengthError, parseJsonObjectField } from "@/lib/formValidation";

const MAX_FEE_JSON_BYTES = 16 * 1024;

/** 平台费 / BYOK 费发布表单（V1.2 WP2）：只产出变更文档 ops，校验与落库由管理面完成。 */
export function ProviderFeeFormSheet({
  open,
  onOpenChange,
  entry,
  initial,
  effectiveTimes,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 已有条目的最近版本；null = 新建条目。 */
  entry: FeeRow | null;
  /** 提案确认预填（新建模式）：字段可继续修改。 */
  initial?: Record<string, unknown> | null;
  /** 预填生效期（提案确认时带出）；不传保持原有清空行为。 */
  effectiveTimes?: { from?: string | null; to?: string | null };
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [providerId, setProviderId] = useState("");
  const [name, setName] = useState("");
  const [feeType, setFeeType] = useState("platform_fee");
  const [basis, setBasis] = useState("topup_amount");
  const [currency, setCurrency] = useState("USD");
  const [chargeTo, setChargeTo] = useState("on_top");
  const [stackGroup, setStackGroup] = useState("");
  const [conditionJson, setConditionJson] = useState(defaultFeeConditionJson());
  const [effectJson, setEffectJson] = useState(defaultFeeEffectJson());
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [effectiveTo, setEffectiveTo] = useState("");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const initialValues = useMemo(() => {
    const source = (entry ?? initial) as unknown as FeeRow | null;
    return {
      id: String(source?.id ?? ""),
      providerId: String(source?.provider_id ?? ""),
      name: String(source?.name ?? ""),
      feeType: source?.fee_type || "platform_fee",
      basis: source?.basis || "topup_amount",
      currency: source?.currency || "USD",
      chargeTo: source?.charge_to || "on_top",
      stackGroup: String(source?.stack_group ?? ""),
      conditionJson: source?.condition_json != null ? prettyFeeJson(source.condition_json) : defaultFeeConditionJson(),
      effectJson: source?.effect_json != null ? prettyFeeJson(source.effect_json) : defaultFeeEffectJson(),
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
    setName(initialValues.name);
    setFeeType(initialValues.feeType);
    setBasis(initialValues.basis);
    setCurrency(initialValues.currency);
    setChargeTo(initialValues.chargeTo);
    setStackGroup(initialValues.stackGroup);
    setConditionJson(initialValues.conditionJson);
    setEffectJson(initialValues.effectJson);
    setEffectiveFrom(initialValues.effectiveFrom);
    setEffectiveTo(initialValues.effectiveTo);
    setNote(initialValues.note);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, {
    id,
    providerId,
    name,
    feeType,
    basis,
    currency,
    chargeTo,
    stackGroup,
    conditionJson,
    effectJson,
    effectiveFrom,
    effectiveTo,
    note,
  });

  const editing = entry !== null;

  const submit = () => {
    const next: Record<string, string> = {};
    const itemId = id.trim();
    if (!ITEM_ID_RE.test(itemId)) next.id = "费用条目编号只能含小写字母、数字、- 和 _，最长 64 个字符";
    const provider = providerId.trim();
    if (provider && !ITEM_ID_RE.test(provider)) next.providerId = "服务商编号只能含小写字母、数字、- 和 _，留空表示通用兜底";
    const nameText = name.trim();
    if (!nameText) next.name = "费用名称必填";
    else if (Array.from(nameText).length > 128) next.name = "费用名称最长 128 个字";
    const group = stackGroup.trim();
    if (group && !ITEM_ID_RE.test(group)) next.stackGroup = "分组编号只能含小写字母、数字、- 和 _，留空表示不分组";
    const { from, to, errors: rangeErrors } = checkEffectiveRange(effectiveFrom, effectiveTo);
    if (rangeErrors.effectiveFrom) next.effectiveFrom = rangeErrors.effectiveFrom;
    if (rangeErrors.effectiveTo) next.effectiveTo = rangeErrors.effectiveTo;
    const noteErr = noteLengthError(note);
    if (noteErr) next.note = noteErr;
    const parsedCondition = parseJsonObjectField(conditionJson || "{}", "条件 JSON", MAX_FEE_JSON_BYTES);
    if (!parsedCondition.ok) next.conditionJson = parsedCondition.error;
    const parsedEffect = parseJsonObjectField(effectJson, "效果 JSON", MAX_FEE_JSON_BYTES);
    if (!parsedEffect.ok) next.effectJson = parsedEffect.error;
    setFieldErrors(next);
    if (Object.keys(next).length > 0 || !parsedCondition.ok || !parsedEffect.ok) return;
    const op: Record<string, unknown> = {
      op: "provider_fee.publish",
      id: itemId,
      provider_id: provider,
      name: nameText,
      fee_type: feeType,
      basis,
      currency,
      charge_to: chargeTo,
      condition_json: parsedCondition.value,
      effect_json: parsedEffect.value,
      effective_from: from,
    };
    if (group) op.stack_group = group;
    if (to) op.effective_to = to;
    if (note.trim()) op.note = note.trim();
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="wide">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "发布新版本 · " + entry.id : "发布平台费 / BYOK 费版本"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            按服务商、费用类型、基数与生效期维护平台费与 BYOK 费：condition_json 描述支付方式 / 账户层级 / 是否 BYOK / 月累计成本，effect_json 描述百分比、固定费、最低额、上限、免额与周期；改配置即新版本，旧版本保留，生效期不能重叠。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="fee-id"
            label="费用条目编号"
            required
            error={fieldErrors.id}
            help={editing ? "编号与范围（服务商 / 类型 / 基数 / 币种）建好后不可改：改配置只追加版本。" : "小写字母、数字、- 和 _，最长 64 字节；建好后不可改。"}
          >
            <Input id="fee-id" value={id} onChange={(e) => setId(e.target.value)} disabled={editing} placeholder="or-card-fee" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField id="fee-provider" label="服务商编号（可空）" error={fieldErrors.providerId}>
              <Input id="fee-provider" value={providerId} onChange={(e) => setProviderId(e.target.value)} disabled={editing} placeholder="留空 = 通用" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
            </FormField>
            <FormField id="fee-currency" label="币种">
              <Select value={currency} onValueChange={setCurrency} disabled={editing}>
                <SelectTrigger id="fee-currency" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="USD" className="text-[length:var(--text-control)]">USD 美元</SelectItem>
                  <SelectItem value="CNY" className="text-[length:var(--text-control)]">CNY 人民币</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <FormField id="fee-name" label="费用名称" required error={fieldErrors.name}>
            <Input id="fee-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="OpenRouter 标准卡平台费" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField id="fee-type" label="费用类型">
              <Select value={feeType} onValueChange={setFeeType} disabled={editing}>
                <SelectTrigger id="fee-type" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {FEE_TYPE_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">{option.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField id="fee-basis" label="费用基数">
              <Select value={basis} onValueChange={setBasis} disabled={editing}>
                <SelectTrigger id="fee-basis" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {FEE_BASIS_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">{option.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField id="fee-charge-to" label="收费去向">
              <Select value={chargeTo} onValueChange={setChargeTo}>
                <SelectTrigger id="fee-charge-to" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {CHARGE_TO_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">{option.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField id="fee-stack" label="分组（可选，同组不叠收）" error={fieldErrors.stackGroup}>
              <Input id="fee-stack" value={stackGroup} onChange={(e) => setStackGroup(e.target.value)} placeholder="openrouter-topup" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
            </FormField>
          </div>

          <FormField
            id="fee-condition"
            label="条件 JSON（对象）"
            error={fieldErrors.conditionJson}
            help="允许键：payment_method（card / crypto / bank_transfer / invoice / other 或数组）、account_tier（standard / business / enterprise 或数组）、byok（布尔）、min_monthly_cost_micros、max_monthly_cost_micros；空对象表示无条件命中。"
          >
            <Textarea
              id="fee-condition"
              value={conditionJson}
              onChange={(e) => setConditionJson(e.target.value)}
              rows={5}
              spellCheck={false}
              placeholder='{"payment_method": "card"}'
              className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
            />
          </FormField>

          <FormField
            id="fee-effect"
            label="效果 JSON（对象）"
            error={fieldErrors.effectJson}
            help="允许键：percentage（0–100）、fixed_micros、minimum_micros、maximum_micros、waiver_micros、period（one_time / day / month / year）；percentage 与 fixed_micros 至少填一个；金额单位为 1e-6 原币（$0.80 = 800000）。"
          >
            <Textarea
              id="fee-effect"
              value={effectJson}
              onChange={(e) => setEffectJson(e.target.value)}
              rows={7}
              spellCheck={false}
              placeholder='{"percentage": "5.5", "minimum_micros": 800000, "period": "one_time"}'
              className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
            />
          </FormField>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField id="fee-effective-from" label="生效起" required error={fieldErrors.effectiveFrom} help="按本地时区选择；生效后旧版本会在该时刻自动关闭。">
              <DateTimePicker id="fee-effective-from" value={effectiveFrom} onChange={setEffectiveFrom} placeholder="选择生效起" />
            </FormField>
            <FormField id="fee-effective-to" label="生效止（可选）" error={fieldErrors.effectiveTo} help="留空 = 长期有效。">
              <DateTimePicker id="fee-effective-to" value={effectiveTo} onChange={setEffectiveTo} placeholder="留空 = 长期有效" clearable />
            </FormField>
          </div>
          <p className="text-[length:var(--text-caption)] text-muted-foreground">
            生效期左闭右开、不允许重叠；新版本起点必须晚于同一条目最近版本起点，上一开放版本会在此刻自动关闭。
          </p>

          <FormField id="fee-note" label="变更说明（可选）" error={fieldErrors.note}>
            <Input id="fee-note" value={note} onChange={(e) => setNote(e.target.value)} placeholder="依据哪个官方价目表 / 调价原因" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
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
