import { useEffect, useState } from "react";
import { Loader2 } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { FormField } from "@/components/app/FormField";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { createAccount, disableAccount, enableAccount, inviteAccount, resetAccountPassword, setAccountRole } from "@/lib/accounts";
import { ROLE_LABELS } from "@/lib/permissions";

import type { AccountAction } from "@/lib/chatFormOps";

export type { AccountAction };

const TITLES: Record<AccountAction["kind"], string> = {
  create: "确认创建账号",
  disable: "确认停用账号",
  enable: "确认启用账号",
  role: "确认修改账号角色",
  invite: "确认重发邀请",
  reset_password: "确认重置账号密码",
};

const CONFIRM_LABELS: Record<AccountAction["kind"], string> = {
  create: "确认创建",
  disable: "确认停用",
  enable: "确认启用",
  role: "确认改角色",
  invite: "确认重发邀请",
  reset_password: "确认重置密码",
};

function roleLabel(role: string | undefined): string {
  if (!role) return "—";
  return ROLE_LABELS[role] ?? role;
}

/** 账号与权限写表单的确认对话框（M12.12-B）：确认后才调既有账号接口；一次性邀请链接交给面板显示。 */
export function AccountActionDialog({
  open,
  action,
  onOpenChange,
  onInvite,
}: {
  open: boolean;
  action: AccountAction | null;
  onOpenChange: (open: boolean) => void;
  onInvite: (loginName: string, url: string) => void;
}) {
  const [step, setStep] = useState<"idle" | "loading" | "done">("idle");
  const [result, setResult] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [adminPassword, setAdminPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ admin?: string; next?: string; confirm?: string }>({});

  useEffect(() => {
    setStep("idle");
    setResult(null);
    setError(null);
    setAdminPassword("");
    setNewPassword("");
    setConfirmPassword("");
    setFieldErrors({});
  }, [open, action]);

  if (!action) return null;
  const target = action.loginName || ("id" in action ? action.id : "");
  const kindLabel = action.kind === "create" ? (action.accountKind === "external" ? "外部账号" : "内部账号") : "";

  const submit = async () => {
    if (step === "loading") return;
    setError(null);
    if (action.kind === "reset_password") {
      const next: { admin?: string; next?: string; confirm?: string } = {};
      if (!adminPassword) next.admin = "要填当前管理员密码";
      if (!newPassword) next.next = "要填新临时密码";
      else if (newPassword !== confirmPassword) next.confirm = "两次输入的新临时密码不一致";
      setFieldErrors(next);
      if (Object.keys(next).length > 0) return;
    }
    setStep("loading");
    try {
      if (action.kind === "create") {
        const res = await createAccount({
          login_name: action.loginName,
          kind: action.accountKind,
          display_name: action.displayName,
          role: action.accountKind === "internal" ? action.role : undefined,
        });
        if (res.invite) {
          onInvite(res.account.login_name, window.location.origin + res.invite.link);
          onOpenChange(false);
          return;
        }
        setResult("已创建账号 " + res.account.login_name);
      } else if (action.kind === "disable") {
        await disableAccount(action.id);
        setResult("已停用账号 " + target + "，其全部会话已撤销");
      } else if (action.kind === "enable") {
        const account = await enableAccount(action.id);
        setResult("已启用账号 " + target + "（当前状态：" + (account.status === "active" ? "已激活" : "待激活") + "）");
      } else if (action.kind === "role") {
        const res = await setAccountRole(action.id, action.role ?? "");
        setResult("已把 " + target + " 的角色改为 " + roleLabel(res.account.role ?? action.role) + "，撤销会话 " + (res.revoked_sessions ?? 0) + " 个");
      } else if (action.kind === "invite") {
        const res = await inviteAccount(action.id);
        onInvite(res.account.login_name, window.location.origin + res.invite.link);
        onOpenChange(false);
        return;
      } else {
        const adminPwd = adminPassword;
        const tempPwd = newPassword;
        try {
          await resetAccountPassword(action.id, tempPwd, adminPwd);
          setResult("已重置 " + target + " 的密码并撤销其全部会话；对方下次登录必须改密");
        } finally {
          setAdminPassword("");
          setNewPassword("");
          setConfirmPassword("");
        }
      }
      setStep("done");
    } catch (e) {
      setStep("idle");
      setError(e instanceof Error ? e.message : "操作失败");
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[520px] rounded-card border-border sm:max-w-[520px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">{TITLES[action.kind]}</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            确认后才调用管理面的账号接口；操作进入账号与权限审计，不写对话记录。
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-2.5 py-1 text-[length:var(--text-section-title)]">
          {step === "done" && result ? (
            <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2.5 text-[length:var(--text-page-desc)] text-ok">{result}</div>
          ) : (
            <>
              <div className="space-y-1 rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
                {action.kind === "create" ? (
                  <>
                    <div>登录名：<b className="font-mono">{action.loginName}</b> · {kindLabel}</div>
                    {action.accountKind === "internal" ? <div>初始角色：{roleLabel(action.role)}</div> : null}
                    {action.displayName ? <div>展示名：{action.displayName}</div> : null}
                    <div className="text-faint">确认后生成一次性邀请链接，只在面板显示一次；链接不进对话记录与日志。</div>
                  </>
                ) : null}
                {action.kind === "disable" ? (
                  <>
                    <div>账号：<b className="font-mono">{target}</b></div>
                    <div className="text-warn">停用后该账号全部会话立即撤销，下一个请求即失效；需要时可再启用恢复。</div>
                  </>
                ) : null}
                {action.kind === "enable" ? (
                  <>
                    <div>账号：<b className="font-mono">{target}</b></div>
                    <div>启用后恢复该账号；有密码的回到已激活，未激活的回到待激活。</div>
                  </>
                ) : null}
                {action.kind === "role" ? (
                  <>
                    <div>账号：<b className="font-mono">{target}</b> → 新角色：{roleLabel(action.role)}</div>
                    <div className="text-warn">改角色会撤销目标全部会话；不能降级最后一个启用的平台超管。</div>
                  </>
                ) : null}
                {action.kind === "invite" ? (
                  <>
                    <div>账号：<b className="font-mono">{target}</b></div>
                    <div>旧邀请链接立即失效，生成新的 7 天一次性邀请链接，只在面板显示一次。</div>
                  </>
                ) : null}
                {action.kind === "reset_password" ? (
                  <>
                    <div>账号：<b className="font-mono">{target}</b></div>
                    <div className="text-warn">重置后该账号全部会话撤销，对方下次登录必须改密。密码只在本次请求中使用，不进对话与日志。</div>
                    <div className="space-y-1.5 pt-1.5">
                      <FormField id="account-admin-password" label="你的当前密码（再认证）" required error={fieldErrors.admin}>
                        <Input
                          id="account-admin-password"
                          type="password"
                          autoComplete="current-password"
                          value={adminPassword}
                          onChange={(e) => {
                            setAdminPassword(e.target.value);
                            if (error) setError(null);
                            if (fieldErrors.admin) setFieldErrors((prev) => ({ ...prev, admin: undefined }));
                          }}
                          placeholder="当前管理员密码"
                          className="h-9 rounded-ctl text-[length:var(--text-control)]"
                        />
                      </FormField>
                      <FormField id="account-new-password" label="新临时密码" required error={fieldErrors.next}>
                        <Input
                          id="account-new-password"
                          type="password"
                          autoComplete="new-password"
                          value={newPassword}
                          onChange={(e) => {
                            setNewPassword(e.target.value);
                            if (error) setError(null);
                            if (fieldErrors.next) setFieldErrors((prev) => ({ ...prev, next: undefined }));
                          }}
                          placeholder="至少 12 位"
                          className="h-9 rounded-ctl text-[length:var(--text-control)]"
                        />
                      </FormField>
                      <FormField id="account-confirm-password" label="再输一次新临时密码" required error={fieldErrors.confirm}>
                        <Input
                          id="account-confirm-password"
                          type="password"
                          autoComplete="new-password"
                          value={confirmPassword}
                          onChange={(e) => {
                            setConfirmPassword(e.target.value);
                            if (error) setError(null);
                            if (fieldErrors.confirm) setFieldErrors((prev) => ({ ...prev, confirm: undefined }));
                          }}
                          placeholder="确认新临时密码"
                          className="h-9 rounded-ctl text-[length:var(--text-control)]"
                        />
                      </FormField>
                    </div>
                  </>
                ) : null}
              </div>
            </>
          )}
          {error ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{error}</div>
          ) : null}
        </div>

        <DialogFooter className="gap-2">
          {step === "done" ? (
            <Button className="h-8.5 bg-primary" onClick={() => onOpenChange(false)}>
              完成
            </Button>
          ) : (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={step === "loading"}>
                取消
              </Button>
              <Button className="h-8.5 bg-primary" onClick={() => void submit()} disabled={step === "loading"}>
                {step === "loading" ? (
                  <>
                    <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> 处理中…
                  </>
                ) : (
                  CONFIRM_LABELS[action.kind]
                )}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
