import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import type { IdentityUser } from "@/lib/identity";

const ID_RE = /^[a-z0-9_-]{1,64}$/;
const MAX_NAME_CHARS = 64;

/** 内部用户表单：新建/编辑资料（类型与编号建好后不可改）；停用/启用走独立行内操作。 */
export function UserFormSheet({
  open,
  onOpenChange,
  user,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  user: IdentityUser | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [kind, setKind] = useState("internal");
  const [loginName, setLoginName] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; loginName?: string; displayName?: string }>({});

  const initialValues = useMemo(
    () => ({
      id: user?.id ?? "",
      kind: user?.kind ?? "internal",
      loginName: user?.login_name ?? "",
      displayName: user?.display_name ?? "",
    }),
    [user],
  );
  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setKind(initialValues.kind);
    setLoginName(initialValues.loginName);
    setDisplayName(initialValues.displayName);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, kind, loginName, displayName });
  const editing = user !== null;

  const submit = () => {
    const next: { id?: string; loginName?: string; displayName?: string } = {};
    const trimmedId = id.trim();
    if (!ID_RE.test(trimmedId)) next.id = "用户编号只能用小写字母、数字、- 和 _，最长 64 个字符";
    const ln = loginName.trim();
    if (ln && (Array.from(ln).length > 128 || /\s/.test(ln))) next.loginName = "登录名最长 128 字，且不能包含空白";
    const dn = displayName.trim();
    if (Array.from(dn).length > MAX_NAME_CHARS) next.displayName = "展示名最长 " + MAX_NAME_CHARS + " 个字";
    setFieldErrors(next);
    if (Object.keys(next).length) return;
    const status = editing ? user.status : "active";
    const op: Record<string, unknown> = {
      op: "user.upsert",
      id: trimmedId,
      kind,
      login_name: ln || null,
      display_name: dn || null,
      enabled: status === "active",
      status,
    };
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑内部用户" : "新建内部用户"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            用户是全局身份，通过组织成员关系和团队成员关系加入组织与团队。提交后先预览差异，确认才落库；停用/启用用列表里的行内操作。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="user-form-id" label="用户编号" required error={fieldErrors.id} help={editing ? "编号建好后不可改：密钥与用量都靠它回溯。" : "全局唯一，建好后不可改。"}>
            <Input id="user-form-id" value={id} onChange={(e) => setId(e.target.value)} disabled={editing} placeholder="user-1" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="user-form-kind" label="类型" help={editing ? "类型建好后不可改。" : "内部员工/外部人员；只有人能拥有登录与密钥。"}>
            <Select value={kind} onValueChange={setKind} disabled={editing}>
              <SelectTrigger id="user-form-kind" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="internal" className="text-[length:var(--text-control)]">内部</SelectItem>
                <SelectItem value="external" className="text-[length:var(--text-control)]">外部</SelectItem>
              </SelectContent>
            </Select>
          </FormField>
          <FormField id="user-form-login" label="登录名（可选）" error={fieldErrors.loginName} help="全局唯一，最长 128 字；留空表示暂不设登录名。">
            <Input id="user-form-login" value={loginName} onChange={(e) => setLoginName(e.target.value)} placeholder="例如 zhangsan" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="user-form-display" label="展示名（可选）" error={fieldErrors.displayName} help={"给人看的名字，最长 " + MAX_NAME_CHARS + " 个字；留空清空。"}>
            <Input id="user-form-display" value={displayName} onChange={(e) => setDisplayName(e.target.value)} placeholder="例如 张三" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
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
