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
import { formatPrice, type PriceRow } from "@/lib/prices";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";
const FALLBACK_NATIVE_OPTIONS = [
  { value: "__all__", label: "不限（通用兜底）" },
  { value: "anthropic_messages", label: "Anthropic Messages" },
  { value: "openai_chat", label: "OpenAI Chat" },
  { value: "openai_responses", label: "OpenAI Responses" },
];

function priceText(micros: number | null | undefined): string {
  return micros === null || micros === undefined ? "" : String(micros);
}

/** 价格版本发布表单（M5.4）：只产出变更文档 ops，校验与落库都在网关二进制里做。 */
export function PriceFormSheet({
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
  entry: PriceRow | null;
  /** 提案确认预填（新建模式）：字段可继续修改。 */
  initial?: Record<string, unknown> | null;
  /** 预填生效期（提案确认时带出）；不传保持原有清空行为。 */
  effectiveTimes?: { from?: string | null; to?: string | null };
  onSubmit: (ops: Record<string, unknown>[], form?: { kind: string; values: Record<string, unknown> }) => void;
}) {
  const [id, setId] = useState("");
  const [providerId, setProviderId] = useState("");
  const [model, setModel] = useState("");
  const [nativeFormat, setNativeFormat] = useState("__all__");
  const [currency, setCurrency] = useState("USD");
  const [inputPrice, setInputPrice] = useState("");
  const [outputPrice, setOutputPrice] = useState("");
  const [cacheRead, setCacheRead] = useState("");
  const [cacheWrite, setCacheWrite] = useState("");
  const [effectiveFrom, setEffectiveFrom] = useState("");
  const [effectiveTo, setEffectiveTo] = useState("");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string | undefined>>({});
  const [spec, setSpec] = useState<FormSpec | null>(null);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchFormSpec("price_publish")
      .then((result) => {
        if (alive) setSpec(result);
      })
      .catch(() => {
        if (alive) setSpec(null);
      });
    return () => {
      alive = false;
    };
  }, [open]);

  const specField = (name: string) => spec?.fields.find((field) => field.name === name);
  const labelOf = (name: string, fallback: string) => specField(name)?.label ?? fallback;
  const requiredOf = (name: string, fallback: boolean) => specField(name)?.required ?? fallback;
  const nativeSpecOptions = specField("native_format")?.options;
  const nativeOptions = nativeSpecOptions && nativeSpecOptions.length > 0
    ? nativeSpecOptions.map((option) => ({ value: option.value === "" ? "__all__" : option.value, label: option.label }))
    : FALLBACK_NATIVE_OPTIONS;
  const currencySpecOptions = specField("currency")?.options;
  const currencyOptions = currencySpecOptions && currencySpecOptions.length > 0
    ? currencySpecOptions
    : [{ value: "USD", label: "USD 美元" }, { value: "CNY", label: "CNY 人民币" }];

  const initialValues = useMemo(() => {
    const source = (entry ?? initial) as unknown as PriceRow | null;
    return {
      id: String(source?.id ?? ""),
      providerId: String(source?.provider_id ?? ""),
      model: String(source?.model ?? ""),
      nativeFormat: source?.native_format || "__all__",
      currency: source?.currency || "USD",
      inputPrice: priceText(source?.input_price_micros),
      outputPrice: priceText(source?.output_price_micros),
      cacheRead: priceText(source?.cache_read_price_micros),
      cacheWrite: priceText(source?.cache_write_price_micros),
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
    setInputPrice(initialValues.inputPrice);
    setOutputPrice(initialValues.outputPrice);
    setCacheRead(initialValues.cacheRead);
    setCacheWrite(initialValues.cacheWrite);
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
    inputPrice,
    outputPrice,
    cacheRead,
    cacheWrite,
    effectiveFrom,
    effectiveTo,
    note,
  });

  const editing = entry !== null;

  const submit = async () => {
    const itemId = id.trim();
    const values: Record<string, unknown> = {
      id: itemId,
      provider_id: providerId.trim(),
      model: model.trim(),
      native_format: nativeFormat === "__all__" ? "" : nativeFormat,
      currency,
      input_price_micros: inputPrice.trim(),
      output_price_micros: outputPrice.trim(),
      cache_read_price_micros: cacheRead.trim(),
      cache_write_price_micros: cacheWrite.trim(),
      effective_from: effectiveFrom.trim(),
      effective_to: effectiveTo.trim(),
      note: note.trim(),
    };
    const checked = await validateForm("price_publish", values);
    if (!checked.ok) {
      const mapped = formErrorMap(checked.errors);
      setFieldErrors({
        id: mapped.id,
        providerId: mapped.provider_id,
        model: mapped.model,
        currency: mapped.currency,
        inputPrice: mapped.input_price_micros,
        outputPrice: mapped.output_price_micros,
        cacheRead: mapped.cache_read_price_micros,
        cacheWrite: mapped.cache_write_price_micros,
        effectiveFrom: mapped.effective_from,
        effectiveTo: mapped.effective_to,
        note: mapped.note,
      });
      return;
    }
    setFieldErrors({});
    const input = Number(inputPrice.trim()) || 0;
    const output = Number(outputPrice.trim()) || 0;
    const read = Number(cacheRead.trim()) || 0;
    const write = cacheWrite.trim() ? Number(cacheWrite.trim()) : null;
    const op: Record<string, unknown> = {
      op: "price.publish",
      id: itemId,
      provider_id: providerId.trim(),
      model: model.trim(),
      native_format: nativeFormat === "__all__" ? "" : nativeFormat,
      currency,
      input_price_micros: input,
      output_price_micros: output,
      cache_read_price_micros: read,
      effective_from: effectiveFrom.trim(),
    };
    if (write !== null) op.cache_write_price_micros = write;
    if (effectiveTo.trim()) op.effective_to = effectiveTo.trim();
    if (note.trim()) op.note = note.trim();
    onSubmit([op], { kind: "price_publish", values });
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "发布新版本 · " + entry.id : "发布价格版本"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            维护 API 按量 token 价格：按模型、服务商、协议面、生效期版本化；改价即新版本，旧版本保留，生效期不能重叠。单价填「币种最小单位 1e-6 × 每百万 token」的整数（USD 即微美元、CNY 即微人民币）。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="price-id"
            label={labelOf("id", "价格条目编号")}
            required={requiredOf("id", true)}
            error={fieldErrors.id}
            help={editing ? "编号与适用范围建好后不可改：改价只追加版本。" : "小写字母、数字、- 和 _，最长 64 字节；建好后不可改。"}
          >
            <Input
              id="price-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="ds-flash-anthropic"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField id="price-provider" label={labelOf("provider_id", "服务商编号（可空）")} error={fieldErrors.providerId}>
              <Input
                id="price-provider"
                value={providerId}
                onChange={(e) => setProviderId(e.target.value)}
                disabled={editing}
                placeholder="留空 = 通用"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="price-currency" label={labelOf("currency", "币种")}>
              <Select value={currency} onValueChange={setCurrency} disabled={editing}>
                <SelectTrigger id="price-currency" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {currencyOptions.map((option) => (
                    <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">{option.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <FormField id="price-model" label={labelOf("model", "模型名")} required={requiredOf("model", true)} error={fieldErrors.model}>
            <Input
              id="price-model"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              disabled={editing}
              placeholder="deepseek-flash"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField
            id="price-native-format"
            label="协议面"
            help="留空表示不限协议面；同一模型的不同协议面可以分别定价。"
          >
            <Select value={nativeFormat} onValueChange={setNativeFormat} disabled={editing}>
              <SelectTrigger id="price-native-format" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {nativeOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField
              id="price-input"
              label={labelOf("input_price_micros", "输入单价（缓存未命中）")}
              required={requiredOf("input_price_micros", true)}
              error={fieldErrors.inputPrice}
              help={inputPrice && /^\d+$/.test(inputPrice.trim()) ? formatPrice(Number(inputPrice), currency) : "整数，1e-6 原币 / 百万 token"}
            >
              <Input
                id="price-input"
                value={inputPrice}
                onChange={(e) => setInputPrice(e.target.value)}
                placeholder="300000"
                inputMode="numeric"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField
              id="price-output"
              label={labelOf("output_price_micros", "输出单价")}
              required={requiredOf("output_price_micros", true)}
              error={fieldErrors.outputPrice}
              help={outputPrice && /^\d+$/.test(outputPrice.trim()) ? formatPrice(Number(outputPrice), currency) : undefined}
            >
              <Input
                id="price-output"
                value={outputPrice}
                onChange={(e) => setOutputPrice(e.target.value)}
                placeholder="1200000"
                inputMode="numeric"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField
              id="price-cache-read"
              label={labelOf("cache_read_price_micros", "缓存读取单价")}
              required={requiredOf("cache_read_price_micros", true)}
              error={fieldErrors.cacheRead}
              help="不支持缓存的模型填与输入价相同"
            >
              <Input
                id="price-cache-read"
                value={cacheRead}
                onChange={(e) => setCacheRead(e.target.value)}
                placeholder="6000"
                inputMode="numeric"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="price-cache-write" label="缓存写入单价（可选）" error={fieldErrors.cacheWrite} help="留空后续按输入价计">
              <Input
                id="price-cache-write"
                value={cacheWrite}
                onChange={(e) => setCacheWrite(e.target.value)}
                placeholder="留空 = 未单独定价"
                inputMode="numeric"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <FormField id="price-effective-from" label={labelOf("effective_from", "生效起")} required={requiredOf("effective_from", true)} error={fieldErrors.effectiveFrom} help="按本地时区选择；生效后旧版本会在该时刻自动关闭。">
              <DateTimePicker id="price-effective-from" value={effectiveFrom} onChange={setEffectiveFrom} placeholder="选择生效起" />
            </FormField>
            <FormField id="price-effective-to" label="生效止（可选）" error={fieldErrors.effectiveTo} help="留空 = 长期有效。">
              <DateTimePicker id="price-effective-to" value={effectiveTo} onChange={setEffectiveTo} placeholder="留空 = 长期有效" clearable />
            </FormField>
          </div>
          <p className="text-[length:var(--text-caption)] text-muted-foreground">
            生效期左闭右开、不允许重叠；新版本起点必须晚于同一条目最近版本起点，上一开放版本会在此刻自动关闭。
          </p>

          <FormField id="price-note" label="变更说明（可选）" error={fieldErrors.note}>
            <Input
              id="price-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="依据哪个官方价目表 / 峰时或非高峰价"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={() => void submit()}>预览变更</Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
