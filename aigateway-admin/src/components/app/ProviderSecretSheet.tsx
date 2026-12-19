import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";

const EMPTY_FORM = { secret: "", again: "" };
import type { Provider } from "@/lib/changes";
import { FormField } from "@/components/app/FormField";

/** 换密钥（M2.1）：只写不读。明文进这一条 op，落库前由网关加密；此后界面只有掩码与指纹。 */
export function ProviderSecretSheet({
  open,
  onOpenChange,
  provider,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  provider: Provider | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
}) {
  const [secret, setSecret] = useState("");
  const [again, setAgain] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ secret?: string; again?: string }>({});

  useEffect(() => {
    if (!open) return;
    setSecret("");
    setAgain("");
    setFieldErrors({});
  }, [open, provider]);

  const submit = () => {
    if (!provider) return;
    const next: { secret?: string; again?: string } = {};
    const value = secret.trim();
    if (!value) next.secret = "密钥不能空";
    else if (value !== again.trim()) next.again = "两次输的不一样";
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    onSubmit([{ op: "provider.set_secret", id: provider.id, secret: value }]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={isFormDirty(open, EMPTY_FORM, { secret, again })}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">给 {provider?.name ?? ""} 换密钥</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            只写不读：存进去以后界面只显示掩码与指纹，想再看到明文只能重新录入。落库后自动重载，下一个请求就用新密钥。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="sk-secret" label="密钥" required error={fieldErrors.secret}>
            <Input
              id="sk-secret"
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={secret}
              onChange={(e) => setSecret(e.target.value)}
              placeholder="粘贴接入方给的 API key"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>
          <FormField id="sk-again" label="再输一遍" required error={fieldErrors.again}>
            <Input
              id="sk-again"
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={again}
              onChange={(e) => setAgain(e.target.value)}
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>
          {provider?.credential_hint ? (
            <p className="text-[length:var(--text-caption)] text-muted-foreground">现在这把是 {provider.credential_hint}，换掉以后掩码会跟着变。</p>
          ) : null}
          <p className="text-[length:var(--text-caption)] text-muted-foreground">密钥交给网关加密后存库，管理面日志与审计里都不会出现明文。</p>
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
