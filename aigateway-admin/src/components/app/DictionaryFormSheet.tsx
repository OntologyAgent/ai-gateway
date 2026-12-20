import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { dictionaryKindText, type DictionaryEntry, type DictionaryKind } from "@/lib/dictionary";
import { FormField } from "@/components/app/FormField";

/** 条目编号与请求路径归属值同形：1–64 字节，只含字母、数字和 - _ . / : */
const ENTRY_ID_RE = /^[A-Za-z0-9._/:-]{1,64}$/;
const MAX_NAME_CHARS = 64;

/** 归属字典表单（M1.4）：只产出变更文档 ops，校验与落库都在网关二进制里做。 */
export function DictionaryFormSheet({
  open,
  onOpenChange,
  kind,
  entry,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  kind: DictionaryKind;
  entry: DictionaryEntry | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [enabled, setEnabled] = useState("1");
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; name?: string }>({});

  const initialValues = useMemo(
    () => ({
      id: entry?.id ?? "",
      name: entry?.name ?? "",
      enabled: entry ? (entry.enabled ? "1" : "0") : "1",
    }),
    [entry],
  );

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setName(initialValues.name);
    setEnabled(initialValues.enabled);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, name, enabled });

  const editing = entry !== null;

  const submit = () => {
    const next: { id?: string; name?: string } = {};
    const entryId = id.trim();
    if (!ENTRY_ID_RE.test(entryId)) next.id = "条目编号只能含字母、数字和 - _ . / :，最长 64 个字符";
    const trimmedName = name.trim();
    if (trimmedName && Array.from(trimmedName).length > MAX_NAME_CHARS) {
      next.name = "名称最长 " + MAX_NAME_CHARS + " 个字，现在 " + Array.from(trimmedName).length + " 个";
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    const op: Record<string, unknown> = { op: "dictionary.upsert", kind, id: entryId, enabled: enabled === "1" };
    if (trimmedName) op.name = trimmedName;
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">
            {editing ? "编辑" : "新建"}{dictionaryKindText(kind)}
          </SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            归属字典用来给用量与成本分摊提供可维护的应用 / 工具归属条目：可改名、可停用，不物理删除。提交后先预览差异，确认才落库；改完即生效，不需要重载网关。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="dict-kind" label="类型" help="在页面上按当前类别新建；两类同表存储、按类型 + 编号唯一。">
            <Input id="dict-kind" value={dictionaryKindText(kind)} disabled className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>

          <FormField
            id="dict-id"
            label="条目编号"
            required
            error={fieldErrors.id}
            help={
              editing
                ? "编号与类型建好后不可改：用量事件与密钥默认归属都靠它回溯。"
                : "与请求路径归属值同形：字母、数字与 - _ . / :，最长 64 字节；建好后不可改。"
            }
          >
            <Input
              id="dict-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="chat-app"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="dict-name" label="名称" error={fieldErrors.name} help="留空就是不设；编辑时清掉，保存后名称也被清掉。">
            <Input
              id="dict-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={"可选，给人看的，最长 " + MAX_NAME_CHARS + " 个字"}
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="dict-status" label="状态" help="停用后不能再作为新密钥的默认应用 / 工具；已签发密钥照常可用。">
            <Select value={enabled} onValueChange={setEnabled}>
              <SelectTrigger id="dict-status" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="1" className="text-[length:var(--text-control)]">启用</SelectItem>
                <SelectItem value="0" className="text-[length:var(--text-control)]">停用</SelectItem>
              </SelectContent>
            </Select>
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
