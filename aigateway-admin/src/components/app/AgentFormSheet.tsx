import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import type { IdentityAgent } from "@/lib/identity";

const ID_RE = /^[a-z0-9_-]{1,64}$/;
const MAX_NAME_CHARS = 64;

/** Agent 表单：新建/编辑展示名；停用/启用与隔离（kill switch）走行内操作。 */
export function AgentFormSheet({
  open,
  onOpenChange,
  agent,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  agent: IdentityAgent | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; name?: string }>({});

  const initialValues = useMemo(
    () => ({ id: agent?.id ?? "", name: agent?.name ?? "" }),
    [agent],
  );
  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setName(initialValues.name);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, name });
  const editing = agent !== null;

  const submit = () => {
    const next: { id?: string; name?: string } = {};
    const trimmedId = id.trim();
    if (!ID_RE.test(trimmedId)) next.id = "Agent 编号只能用小写字母、数字、- 和 _，最长 64 个字符";
    const trimmedName = name.trim();
    if (Array.from(trimmedName).length > MAX_NAME_CHARS) next.name = "名称最长 " + MAX_NAME_CHARS + " 个字";
    setFieldErrors(next);
    if (Object.keys(next).length) return;
    onSubmit([
      {
        op: "agent.upsert",
        id: trimmedId,
        name: trimmedName || null,
        enabled: editing ? agent.enabled : true,
        kill_switch: editing ? agent.kill_switch : false,
      },
    ]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑 Agent" : "新建 Agent"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            Agent 是独立实体，通过技能密钥（agent_id）调用网关；停用或被隔离时其名下密钥全部认证失败。提交后先预览差异，确认才落库。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="agent-form-id" label="Agent 编号" required error={fieldErrors.id} help={editing ? "编号建好后不可改：密钥归属与用量都靠它回溯。" : "租户内唯一，建好后不可改。"}>
            <Input id="agent-form-id" value={id} onChange={(e) => setId(e.target.value)} disabled={editing} placeholder="agent-1" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="agent-form-name" label="名称（可选）" error={fieldErrors.name} help={"给人看的名字，最长 " + MAX_NAME_CHARS + " 个字；留空清空。"}>
            <Input id="agent-form-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="例如 客服机器人" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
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
