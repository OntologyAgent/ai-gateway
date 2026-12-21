import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { noteLengthError } from "@/lib/formValidation";
import type { Endpoint } from "@/lib/endpoints";
import type { EndpointBindingRow } from "@/lib/prices";

const NONE = "__none__";

/** 接入点价格绑定表单（M2.7）：给一个接入点选价格条目，只产出变更文档 ops。 */
export function EndpointBindingFormSheet({
  open,
  onOpenChange,
  entry,
  endpoints,
  priceOptions,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  entry: EndpointBindingRow | null;
  endpoints: Endpoint[];
  priceOptions: { id: string; label: string }[];
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [endpointId, setEndpointId] = useState("");
  const [priceId, setPriceId] = useState("");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const initialValues = useMemo(
    () => ({
      endpointId: entry?.endpoint_id ?? "",
      priceId: entry?.price_id ?? "",
      note: entry?.note ?? "",
    }),
    [entry]
  );

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setEndpointId(initialValues.endpointId);
    setPriceId(initialValues.priceId);
    setNote(initialValues.note);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { endpointId, priceId, note });
  const editing = entry !== null;

  const endpointChoices = useMemo(() => {
    const list = endpoints.map((item) => ({
      id: item.id,
      label: item.id + " · " + item.model_name + " · " + item.native_format + (item.enabled ? "" : "（停用）"),
    }));
    if (endpointId && !list.some((item) => item.id === endpointId)) {
      list.unshift({ id: endpointId, label: endpointId + "（登记库未找到）" });
    }
    return list;
  }, [endpoints, endpointId]);

  const priceChoices = useMemo(() => {
    const list = [...priceOptions];
    if (priceId && !list.some((item) => item.id === priceId)) {
      list.unshift({ id: priceId, label: priceId + "（价格条目未找到）" });
    }
    return list;
  }, [priceOptions, priceId]);

  const submit = () => {
    const next: Record<string, string> = {};
    if (!endpointId) next.endpointId = "请选择接入点";
    if (!priceId) next.priceId = "请选择价格条目";
    const noteErr = noteLengthError(note);
    if (noteErr) next.note = noteErr;
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    onSubmit([
      {
        op: "endpoint_price_binding.upsert",
        endpoint_id: endpointId,
        price_id: priceId,
        note: note.trim(),
      },
    ]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">
            {editing ? "修改接入点绑价 · " + entry.endpoint_id : "绑定接入点价格"}
          </SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            判价优先按接入点绑定的价格条目在事件时间选最新生效版本；绑定价未生效时回退按模型 / 服务商 / 协议面匹配。绑价写入审计，不需要重载网关。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="binding-endpoint"
            label="接入点"
            required
            error={fieldErrors.endpointId}
            help={editing ? "接入点编号是定位键，建好后不可改；要换接入点请新建一条。" : "来自登记库 endpoints；没有可选接入点时先登记接入点。"}
          >
            <Select value={endpointId || NONE} onValueChange={(value) => setEndpointId(value === NONE ? "" : value)} disabled={editing}>
              <SelectTrigger id="binding-endpoint" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue placeholder="选择接入点" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE} disabled className="text-[length:var(--text-control)]">请选择接入点</SelectItem>
                {endpointChoices.map((item) => (
                  <SelectItem key={item.id} value={item.id} className="font-mono text-[length:var(--text-control)]">
                    {item.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          <FormField
            id="binding-price"
            label="绑定价格条目"
            required
            error={fieldErrors.priceId}
            help="价格条目按版本管理；这里绑定条目编号，实际版本按事件时间推导。"
          >
            <Select value={priceId || NONE} onValueChange={(value) => setPriceId(value === NONE ? "" : value)}>
              <SelectTrigger id="binding-price" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue placeholder="选择价格条目" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE} disabled className="text-[length:var(--text-control)]">请选择价格条目</SelectItem>
                {priceChoices.map((item) => (
                  <SelectItem key={item.id} value={item.id} className="font-mono text-[length:var(--text-control)]">
                    {item.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          <FormField id="binding-note" label="备注（可选）" error={fieldErrors.note}>
            <Input
              id="binding-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="该接入点固定按 Anthropic 面价格计费"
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
