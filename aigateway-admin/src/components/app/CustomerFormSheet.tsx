import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import type { IdentityCustomer } from "@/lib/identity";

const ID_RE = /^[a-z0-9_-]{1,64}$/;
const MAX_NAME_CHARS = 64;

/** 客户表单：新建/编辑名称与别名；客户是租户级目录，没有启停开关。 */
export function CustomerFormSheet({
  open,
  onOpenChange,
  customer,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  customer: IdentityCustomer | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [alias, setAlias] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; name?: string; alias?: string }>({});

  const initialValues = useMemo(
    () => ({ id: customer?.id ?? "", name: customer?.name ?? "", alias: customer?.alias ?? "" }),
    [customer],
  );
  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setName(initialValues.name);
    setAlias(initialValues.alias);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, name, alias });
  const editing = customer !== null;

  const submit = () => {
    const next: { id?: string; name?: string; alias?: string } = {};
    const trimmedId = id.trim();
    if (!ID_RE.test(trimmedId)) next.id = "客户编号只能用小写字母、数字、- 和 _，最长 64 个字符";
    const trimmedName = name.trim();
    if (Array.from(trimmedName).length > MAX_NAME_CHARS) next.name = "名称最长 " + MAX_NAME_CHARS + " 个字";
    const trimmedAlias = alias.trim();
    if (Array.from(trimmedAlias).length > MAX_NAME_CHARS) next.alias = "别名最长 " + MAX_NAME_CHARS + " 个字";
    setFieldErrors(next);
    if (Object.keys(next).length) return;
    onSubmit([{ op: "customer.upsert", id: trimmedId, name: trimmedName || null, alias: trimmedAlias || null }]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑客户" : "新建客户"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            客户是租户级目录，请求头 x-ai-gateway-customer-id 带上客户编号后，用量事件按客户维度汇总。提交后先预览差异，确认才落库。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="customer-form-id" label="客户编号" required error={fieldErrors.id} help={editing ? "编号建好后不可改：用量事件靠它回溯。" : "租户内唯一，建好后不可改。"}>
            <Input id="customer-form-id" value={id} onChange={(e) => setId(e.target.value)} disabled={editing} placeholder="cust-acme" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="customer-form-name" label="名称（可选）" error={fieldErrors.name} help={"给客户看的名称，最长 " + MAX_NAME_CHARS + " 个字；留空清空。"}>
            <Input id="customer-form-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="例如 Acme 公司" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="customer-form-alias" label="别名（可选）" error={fieldErrors.alias} help={"简短别名，最长 " + MAX_NAME_CHARS + " 个字；留空清空。"}>
            <Input id="customer-form-alias" value={alias} onChange={(e) => setAlias(e.target.value)} placeholder="例如 acme" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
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
