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
import { RULE_MODEL_TYPE_OPTIONS, defaultRuleJson, prettyRuleJson, type RuleRow } from "@/lib/rules";

import { ITEM_ID_RE, checkEffectiveRange, noteLengthError, parseJsonObjectField } from "@/lib/formValidation";

type FieldErrors = Partial<
  Record<"id" | "provider" | "model" | "basePrice" | "effectiveFrom" | "effectiveTo" | "note" | "ruleJson", string>
>;
const NATIVE_OPTIONS = [
  { value: "__all__", label: "不限（通用兜底）" },
  { value: "anthropic_messages", label: "Anthropic Messages" },
  { value: "openai_chat", label: "OpenAI Chat" },
  { value: "openai_responses", label: "OpenAI Responses" },
];

/** 计价规则版本发布表单（V1.2 WP1）：只产出变更文档 ops，校验与落库由管理面完成。 */
export function RuleFormSheet({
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
  entry: RuleRow | null;
  /** 提案确认预填（新建模式）：字段可继续修改。 */
  initial?: Record<string, unknown> | null;
  /** 预填生效期（提案确认时带出）；不传保持原有清空行为。 */
  effectiveTimes?: { from?: string | null; to?: string | null };
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [providerId, setProviderId] = useState("");
  const [model, setModel] = useState("");
  const [nativeFormat, setNativeFormat] = useState("__all__");
  const [currency, setCurrency] = useState("USD");
  const [basePriceId, setBasePriceId] = useState("");
  const [modelType, setModelType] = useState("rule_set");
  const [ruleJson, setRuleJson] = useState(defaultRuleJson("rule_set"));
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [effectiveTo, setEffectiveTo] = useState("");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});

  const initialValues = useMemo(() => {
    const source = (entry ?? initial) as unknown as RuleRow | null;
    const nextType = source?.pricing_model_type || "rule_set";
    return {
      id: String(source?.id ?? ""),
      providerId: String(source?.provider_id ?? ""),
      model: String(source?.model ?? ""),
      nativeFormat: source?.native_format || "__all__",
      currency: source?.currency || "USD",
      basePriceId: String(source?.base_price_id ?? ""),
      modelType: nextType,
      ruleJson: source?.rule_json != null ? prettyRuleJson(source.rule_json) : defaultRuleJson(nextType),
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
    setModel(initialValues.model);
    setNativeFormat(initialValues.nativeFormat);
    setCurrency(initialValues.currency);
    setBasePriceId(initialValues.basePriceId);
    setModelType(initialValues.modelType);
    setRuleJson(initialValues.ruleJson);
    setEffectiveFrom(initialValues.effectiveFrom);
    setEffectiveTo(initialValues.effectiveTo);
    setNote(initialValues.note);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, {
    id,
    providerId,
    model,
    nativeFormat,
    currency,
    basePriceId,
    modelType,
    ruleJson,
    effectiveFrom,
    effectiveTo,
    note,
  });

  const editing = entry !== null;

  const changeModelType = (next: string) => {
    const trimmed = ruleJson.trim();
    const previousDefault = defaultRuleJson(modelType).trim();
    setModelType(next);
    if (!trimmed || trimmed === previousDefault) setRuleJson(defaultRuleJson(next));
  };

  const submit = () => {
    const next: FieldErrors = {};
    const itemId = id.trim();
    if (!ITEM_ID_RE.test(itemId)) {
      next.id = "规则条目编号只能含小写字母、数字、- 和 _，最长 64 个字符";
    }
    const provider = providerId.trim();
    if (provider && !ITEM_ID_RE.test(provider)) {
      next.provider = "服务商编号只能含小写字母、数字、- 和 _，留空表示通用兜底";
    }
    if (!model.trim()) {
      next.model = "模型名必填";
    }
    const baseId = basePriceId.trim();
    if (baseId && !ITEM_ID_RE.test(baseId)) {
      next.basePrice = "基础价格条目编号只能含小写字母、数字、- 和 _，留空表示不绑定";
    }
    const { from, to, errors: rangeErrors } = checkEffectiveRange(effectiveFrom, effectiveTo);
    if (rangeErrors.effectiveFrom) next.effectiveFrom = rangeErrors.effectiveFrom;
    if (rangeErrors.effectiveTo) next.effectiveTo = rangeErrors.effectiveTo;
    const noteErr = noteLengthError(note);
    if (noteErr) next.note = noteErr;
    const parsedJson = parseJsonObjectField(ruleJson, "规则 JSON");
    if (!parsedJson.ok) next.ruleJson = parsedJson.error;
    setFieldErrors(next);
    if (Object.keys(next).length > 0 || !parsedJson.ok) return;
    const parsed = parsedJson.value;
    const op: Record<string, unknown> = {
      op: "price_rule.publish",
      id: itemId,
      provider_id: provider,
      model: model.trim(),
      native_format: nativeFormat === "__all__" ? "" : nativeFormat,
      currency,
      pricing_model_type: modelType,
      rule_json: parsed,
      effective_from: from,
    };
    if (baseId) op.base_price_id = baseId;
    if (to) op.effective_to = to;
    if (note.trim()) op.note = note.trim();
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="wide">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "发布新版本 · " + entry.id : "发布计价规则版本"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            按模型、服务商、协议面、生效期维护类型化计价规则：用 rule_json 描述原语组件、条件与修饰、CEL 表达式与积分；改规则即新版本，旧版本保留，生效期不能重叠。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="rule-id"
            label="规则条目编号"
            required
            error={fieldErrors.id}
            help={editing ? "编号与适用范围建好后不可改：改规则只追加版本。" : "小写字母、数字、- 和 _，最长 64 字节；建好后不可改。"}
          >
            <Input
              id="rule-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="ds-peak-rule"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="rule-provider" label="服务商编号（可空）" error={fieldErrors.provider}>
              <Input
                id="rule-provider"
                value={providerId}
                onChange={(e) => setProviderId(e.target.value)}
                disabled={editing}
                placeholder="留空 = 通用"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="rule-currency" label="币种">
              <Select value={currency} onValueChange={setCurrency} disabled={editing}>
                <SelectTrigger id="rule-currency" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="USD">USD 美元</SelectItem>
                  <SelectItem value="CNY">CNY 人民币</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <FormField id="rule-model" label="模型名" required error={fieldErrors.model}>
            <Input
              id="rule-model"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              disabled={editing}
              placeholder="deepseek-flash"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="rule-native-format" label="协议面">
              <Select value={nativeFormat} onValueChange={setNativeFormat} disabled={editing}>
                <SelectTrigger id="rule-native-format" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {NATIVE_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField id="rule-base-price" label="基础价格条目（可选）" error={fieldErrors.basePrice}>
              <Input
                id="rule-base-price"
                value={basePriceId}
                onChange={(e) => setBasePriceId(e.target.value)}
                placeholder="ds-flash-anthropic"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          </div>
          <p className="text-[length:var(--text-caption)] text-faint">基础价格条目留空表示规则自带完整组件或只做修饰 / 积分；填写时其服务商、模型、协议面、币种必须与规则一致。</p>

          <FormField id="rule-model-type" label="定价模型类型">
            <Select value={modelType} onValueChange={changeModelType}>
              <SelectTrigger id="rule-model-type" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {RULE_MODEL_TYPE_OPTIONS.map((option) => (
                  <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          <FormField
            id="rule-json"
            label="规则 JSON（对象）"
            required
            error={fieldErrors.ruleJson}
            help="rule_set 支持 components（原语组件）、modifiers（修饰叠放）、credits（积分）；原语类型使用 meter + params。服务端会静态校验结构、原语名、条件与 CEL 表达式，最长 64KB。"
          >
            <Textarea
              id="rule-json"
              value={ruleJson}
              onChange={(e) => setRuleJson(e.target.value)}
              rows={13}
              spellCheck={false}
              placeholder='{"include_base_price": true, "components": [], "modifiers": [], "credits": []}'
              className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
            />
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="rule-effective-from" label="生效起" required error={fieldErrors.effectiveFrom} help="按本地时区选择；生效后旧版本会在该时刻自动关闭。">
              <DateTimePicker id="rule-effective-from" value={effectiveFrom} onChange={setEffectiveFrom} placeholder="选择生效起" />
            </FormField>
            <FormField id="rule-effective-to" label="生效止（可选）" error={fieldErrors.effectiveTo} help="留空 = 长期有效。">
              <DateTimePicker id="rule-effective-to" value={effectiveTo} onChange={setEffectiveTo} placeholder="留空 = 长期有效" clearable />
            </FormField>
          </div>
          <p className="text-[length:var(--text-caption)] text-faint">生效期左闭右开、不允许重叠；新版本起点必须晚于同一条目最近版本起点，上一开放版本会在此刻自动关闭。</p>

          <FormField id="rule-note" label="变更说明（可选）" error={fieldErrors.note}>
            <Input
              id="rule-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="规则依据 / 峰时非峰时 / 分档说明"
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
