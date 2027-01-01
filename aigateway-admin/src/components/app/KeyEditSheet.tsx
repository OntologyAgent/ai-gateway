import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import { keyTypeText, keyTypeOf, type VirtualKey } from "@/lib/keys";

const MAX_NOTE_CHARS = 256;

/** 密钥编辑：改备注、别名、可用模型与到期（归属不可原地改，换归属只能轮换重签；到期可独立修改或清空）；产出 key.set_note / key.set_alias / key.set_allowed_models / key.set_expiry。 */
export function KeyEditSheet({
  open,
  onOpenChange,
  row,
  onSubmit,
  expirySupported = false,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  row: VirtualKey | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
  expirySupported?: boolean | null;
}) {
  const [note, setNote] = useState("");
  const [alias, setAlias] = useState("");
  const [modelsText, setModelsText] = useState("");
  const [expiresAt, setExpiresAt] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ note?: string; alias?: string; expires?: string }>({});

  const initialValues = useMemo(
    () => ({
      note: row?.note ?? "",
      alias: row?.key_alias ?? "",
      modelsText: (row?.allowed_models ?? []).join(", "),
      expiresAt: row?.expires_at ?? "",
    }),
    [row],
  );
  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setNote(initialValues.note);
    setAlias(initialValues.alias);
    setModelsText(initialValues.modelsText);
    setExpiresAt(expirySupported ? initialValues.expiresAt : "");
  }, [open, initialValues, expirySupported]);

  const dirty = isFormDirty(open, initialValues, { note, alias, modelsText, expiresAt: expirySupported ? expiresAt : initialValues.expiresAt });
  const submit = () => {
    if (!row) return;
    const trimmedNote = note.trim();
    if (Array.from(trimmedNote).length > MAX_NOTE_CHARS) {
      setFieldErrors({ note: "备注最长 " + MAX_NOTE_CHARS + " 个字" });
      return;
    }
    const trimmedAlias = alias.trim();
    const nextErrors: { note?: string; alias?: string; expires?: string } = {};
    if (Array.from(trimmedAlias).length > 128) nextErrors.alias = "密钥别名最长 128 字";
    if (expirySupported && expiresAt !== initialValues.expiresAt) {
      if (expiresAt && !Number.isFinite(Date.parse(expiresAt))) nextErrors.expires = "到期时间读不出来，换一个时间";
      else if (expiresAt && Date.parse(expiresAt) <= Date.now()) nextErrors.expires = "到期时间已经过去：要选一个将来的时间，或者留空表示永不过期";
    }
    setFieldErrors(nextErrors);
    if (Object.keys(nextErrors).length > 0) return;
    const ops: Record<string, unknown>[] = [];
    if (trimmedNote !== (row.note ?? "")) {
      ops.push({ op: "key.set_note", id: row.id, note: trimmedNote || null });
    }
    if (row.key_alias !== undefined && trimmedAlias !== (row.key_alias ?? "")) {
      ops.push({ op: "key.set_alias", id: row.id, key_alias: trimmedAlias || null });
    }
    const nextModels = Array.from(new Set(modelsText.split(",").map((item) => item.trim()).filter(Boolean)));
    const currentModels = row.allowed_models ?? [];
    if (nextModels.join(",") !== currentModels.join(",")) {
      ops.push({ op: "key.set_allowed_models", id: row.id, allowed_models: nextModels });
    }
    if (expirySupported && expiresAt !== initialValues.expiresAt) {
      ops.push({ op: "key.set_expiry", id: row.id, expires_at: expiresAt || null });
    }
    if (ops.length > 0) onSubmit(ops);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">编辑密钥</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            {row ? row.key_prefix ? row.key_prefix + "… · " + row.id : row.id : ""}（{row ? keyTypeText(keyTypeOf(row)) : ""}）。归属不可原地修改，要换归属或组织只能轮换重签；到期时间可在此独立修改或清空（留空为永不过期），不必通过轮换。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="key-edit-note" label="备注（可选）" error={fieldErrors.note} help={"最长 " + MAX_NOTE_CHARS + " 个字；留空清空。"}>
            <Input id="key-edit-note" value={note} onChange={(e) => setNote(e.target.value)} placeholder="这把手钥给谁用、用在哪" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          {row?.key_alias !== undefined ? (
            <FormField id="key-edit-alias" label="密钥别名（可选）" error={fieldErrors.alias} help="给人看的短标签，最长 128 字；留空清空。">
              <Input id="key-edit-alias" value={alias} onChange={(e) => setAlias(e.target.value)} placeholder="例如 客服机器人生产" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
          ) : null}
          <FormField id="key-edit-models" label="可用模型（可选）" help="用逗号分隔模型组名单；留空表示不限制模型。">
            <Input id="key-edit-models" value={modelsText} onChange={(e) => setModelsText(e.target.value)} placeholder="deepseek-chat, deepseek-v4-pro" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>
          {expirySupported === false ? (
            <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
              网关启动时没有看到密钥库的到期列（virtual_keys.expires_at），到期时间不会生效，所以这里先不显示到期项。给 virtual_keys 表补上这一列、重启网关后再来改到期时间。
            </p>
          ) : null}
          {expirySupported ? (
            <FormField id="key-edit-expires" label="到期时间（可选）" error={fieldErrors.expires} help="到期时间可在此独立修改或清空（留空为永不过期）；修改属于敏感操作，预览确认时需要二次验证。已过期密钥改到将来或清空为永不过期后都会重新可用。">
              <DateTimePicker
                id="key-edit-expires"
                value={expiresAt}
                onChange={setExpiresAt}
                clearable
                placeholder="留空 = 永不过期"
              />
            </FormField>
          ) : null}
        </div>
        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit} disabled={!dirty}>预览变更</Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
