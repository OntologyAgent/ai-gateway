import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { noteLengthError, modelNameError } from "@/lib/formValidation";
import type { ModelAliasRow } from "@/lib/prices";

/** 模型别名表单（M3.4）：三段映射（别名 → 实际模型 → 计价模型），只产出变更文档 ops。 */
export function ModelAliasFormSheet({
  open,
  onOpenChange,
  entry,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  entry: ModelAliasRow | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [alias, setAlias] = useState("");
  const [actualModel, setActualModel] = useState("");
  const [priceModel, setPriceModel] = useState("");
  const [enabled, setEnabled] = useState("1");
  const [note, setNote] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  const initialValues = useMemo(
    () => ({
      alias: entry?.alias ?? "",
      actualModel: entry?.actual_model ?? "",
      priceModel: entry?.price_model ?? "",
      enabled: entry ? (entry.enabled ? "1" : "0") : "1",
      note: entry?.note ?? "",
    }),
    [entry]
  );

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setAlias(initialValues.alias);
    setActualModel(initialValues.actualModel);
    setPriceModel(initialValues.priceModel);
    setEnabled(initialValues.enabled);
    setNote(initialValues.note);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { alias, actualModel, priceModel, enabled, note });
  const editing = entry !== null;

  const submit = () => {
    const next: Record<string, string> = {};
    const aliasErr = modelNameError(alias, "别名");
    if (aliasErr) next.alias = aliasErr;
    const actualErr = modelNameError(actualModel, "实际模型");
    if (actualErr) next.actualModel = actualErr;
    if (priceModel.trim()) {
      const priceErr = modelNameError(priceModel, "计价模型");
      if (priceErr) next.priceModel = priceErr;
    }
    const noteErr = noteLengthError(note);
    if (noteErr) next.note = noteErr;
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    onSubmit([
      {
        op: "model_alias.upsert",
        alias: alias.trim(),
        actual_model: actualModel.trim(),
        price_model: priceModel.trim(),
        enabled: enabled === "1",
        note: note.trim(),
      },
    ]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">
            {editing ? "编辑模型别名 · " + entry.alias : "新建模型别名"}
          </SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            把客户端请求名或上游回显名映射到实际模型与计价模型；计价模型留空表示与同实际模型计价。停用后该别名不再参与判价，不删除映射；保存即写入审计，不需要重载网关。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="alias-alias"
            label="别名（请求名 / 上游回显名）"
            required
            error={fieldErrors.alias}
            help={editing ? "别名是定位键，建好后不可改；要换名字请新建一条并停用旧别名。" : "与用量事件里的模型名完全一致；按原样保存。"}
          >
            <Input
              id="alias-alias"
              value={alias}
              onChange={(e) => setAlias(e.target.value)}
              disabled={editing}
              placeholder="deepseek-v4-flash"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="alias-actual" label="实际模型" required error={fieldErrors.actualModel} help="别名命中后指向实际运行的模型名。">
            <Input
              id="alias-actual"
              value={actualModel}
              onChange={(e) => setActualModel(e.target.value)}
              placeholder="DeepSeek-V4.1-Flash-1214"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="alias-price-model" label="计价模型（可空）" error={fieldErrors.priceModel} help="留空 = 按实际模型名匹配价格条目；填了则改按这里填的模型名匹配。">
            <Input
              id="alias-price-model"
              value={priceModel}
              onChange={(e) => setPriceModel(e.target.value)}
              placeholder="deepseek-flash"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="alias-enabled" label="状态" help="停用后判价忽略该别名，按原始模型名继续匹配。">
            <Select value={enabled} onValueChange={setEnabled}>
              <SelectTrigger id="alias-enabled" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="1" className="text-[length:var(--text-control)]">启用</SelectItem>
                <SelectItem value="0" className="text-[length:var(--text-control)]">停用</SelectItem>
              </SelectContent>
            </Select>
          </FormField>

          <FormField id="alias-note" label="备注（可选）" error={fieldErrors.note}>
            <Input
              id="alias-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="旧名仍可调用，实际由 Flash 服务"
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
