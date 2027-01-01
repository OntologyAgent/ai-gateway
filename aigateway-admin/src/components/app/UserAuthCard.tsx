import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Copy, Loader2, RefreshCw, UserPlus } from "pulsoicon-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { useCan } from "@/lib/permissions";
import { INTERNAL_ROLE_OPTIONS, ROLE_LABELS } from "@/lib/permissions";
import { userAuthActionVisibility, type ResetLinkResult } from "@/lib/userAuthActions";
import {
  disableAccount,
  enableAccount,
  getAccountDetail,
  inviteAccount,
  issueResetLink,
  createAccount,
  resetAccountPassword,
  revokeAccountSession,
  revokeAllAccountSessions,
  setAccountRole,
  type AccountDetail,
  type AccountRow,
} from "@/lib/accounts";

const STATUS_LABEL: Record<string, string> = { invited: "待激活", active: "已激活", disabled: "已停用" };
const KIND_LABEL: Record<string, string> = { internal: "内部", external: "外部" };

function fmt(ts: string | null | undefined): string {
  if (!ts) return "—";
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? ts : d.toLocaleString();
}

function fmtUnix(ts: number | null | undefined): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString();
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      type="button"
      size="sm"
      variant="outline"
      className="h-7 gap-1.5"
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 2000);
        });
      }}
    >
      <Copy className="size-3" /> {copied ? "已复制" : "复制"}
    </Button>
  );
}

export function UserAuthCard({
  userId,
  userKind,
  defaultLoginName,
  defaultDisplayName,
  refreshSignal = 0,
  onChanged,
  onAuthState,
}: {
  userId: string;
  userKind: string;
  defaultLoginName?: string | null;
  defaultDisplayName?: string | null;
  refreshSignal?: number;
  onChanged?: () => void;
  onAuthState?: (account: AccountRow | null) => void;
}) {
  const can = useCan();
  const canRead = can("account.read");
  const canWrite = can("account.write");
  const [detail, setDetail] = useState<AccountDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [inviteBox, setInviteBox] = useState<{ login_name: string; url: string } | null>(null);
  const [resetLink, setResetLink] = useState<ResetLinkResult | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [createLogin, setCreateLogin] = useState("");
  const [createDisplay, setCreateDisplay] = useState("");
  const [createRole, setCreateRole] = useState("internal_readonly");
  const [roleOpen, setRoleOpen] = useState(false);
  const [roleValue, setRoleValue] = useState("internal_readonly");
  const [resetNew, setResetNew] = useState("");
  const [resetConfirm, setResetConfirm] = useState("");
  const resetNewRef = useRef("");
  const resetConfirmRef = useRef("");
  const writer = useWriteConfirm();
  const [confirm, setConfirm] = useState<{
    title: string;
    description: string;
    action: () => Promise<void>;
  } | null>(null);

  const pushAuthState = useCallback((account: AccountRow | null) => {
    onAuthState?.(account);
  }, [onAuthState]);

  const load = useCallback(() => {
    if (!canRead) {
      setDetail(null);
      setLoading(false);
      setError(null);
      pushAuthState(null);
      return;
    }
    setLoading(true);
    getAccountDetail(userId)
      .then((payload) => {
        setDetail(payload);
        setError(null);
        pushAuthState(payload?.account ?? null);
      })
      .catch((e: Error) => {
        setError(e.message);
        setDetail(null);
        pushAuthState(null);
      })
      .finally(() => setLoading(false));
  }, [canRead, userId, pushAuthState]);

  useEffect(() => {
    if (!canRead) {
      setDetail(null);
      setLoading(false);
      setError(null);
      pushAuthState(null);
      return;
    }
    load();
  }, [canRead, load, pushAuthState, refreshSignal]);

  useEffect(() => {
    setInviteBox(null);
    setResetLink(null);
  }, [userId]);

  const run = async (key: string, fn: () => Promise<void>) => {
    setBusy(key);
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusy(null);
    }
  };

  const openCreate = () => {
    setCreateLogin(defaultLoginName || userId);
    setCreateDisplay(defaultDisplayName || "");
    setCreateRole("internal_readonly");
    setError(null);
    setCreateOpen(true);
  };

  const submitCreate = () => {
    if (!createLogin.trim()) return;
    const input = {
      user_id: userId,
      login_name: createLogin.trim(),
      kind: userKind === "external" ? "external" : "internal",
      display_name: createDisplay.trim(),
      role: userKind === "external" ? undefined : createRole,
    };
    writer.open({
      kind: "account_create",
      target: input.login_name,
      params: { ...input, invite: true },
      title: "确认创建账号",
      confirmLabel: "确认创建",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        const res = await createAccount(input, token);
        const invite = res.invite
          ? { loginName: res.account.login_name, url: window.location.origin + res.invite.link }
          : null;
        return { ok: true, message: "已创建账号 " + res.account.login_name, data: invite ? { invite } : undefined };
      },
      onDone: (res) => {
        const invite = res.data?.invite as { loginName: string; url: string } | undefined;
        if (invite) setInviteBox({ login_name: invite.loginName, url: invite.url });
        setCreateOpen(false);
        load();
        onChanged?.();
      },
    });
  };

  const reissueInvite = () => {
    writer.open({
      kind: "account_invite",
      target: userId,
      params: {},
      title: "确认重发邀请",
      confirmLabel: "确认重发",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        const res = await inviteAccount(userId, token);
        return {
          ok: true,
          message: "已重发邀请：" + res.account.login_name,
          data: { invite: { loginName: res.account.login_name, url: window.location.origin + res.invite.link } },
        };
      },
      onDone: (res) => {
        const invite = res.data?.invite as { loginName: string; url: string } | undefined;
        if (invite) setInviteBox({ login_name: invite.loginName, url: invite.url });
        load();
        onChanged?.();
      },
    });
  };

  const submitRole = () => {
    writer.open({
      kind: "account_role",
      target: userId,
      params: { role: roleValue },
      title: "确认修改账号角色",
      confirmLabel: "确认修改",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        const res = await setAccountRole(userId, roleValue, token);
        return {
          ok: true,
          message:
            "已把 " + userId + " 的角色改为 " + (ROLE_LABELS[res.account.role ?? roleValue] ?? res.account.role ?? roleValue) +
            "，撤销会话 " + (res.revoked_sessions ?? 0) + " 个",
        };
      },
      onDone: () => {
        setRoleOpen(false);
        load();
        onChanged?.();
      },
    });
  };

  const openReset = () => {
    resetNewRef.current = "";
    resetConfirmRef.current = "";
    setResetNew("");
    setResetConfirm("");
    writer.open({
      kind: "account_reset_password",
      target: userId,
      params: {},
      title: "确认重置账号密码",
      description: "重置后该账号全部会话撤销，对方下次登录必须改密。密码只在本次请求中使用，不进对话与日志。",
      reauth: true,
      reauthHint: "输入你的当前管理员密码；重置后对方下次登录必须改密。",
      confirmLabel: "确认重置密码",
      execute: async ({ token, password }): Promise<ConfirmActionResult> => {
        const next = resetNewRef.current;
        if (!next) return { ok: false, failure: "要填新临时密码" };
        if (next !== resetConfirmRef.current) return { ok: false, failure: "两次输入的新临时密码不一致" };
        await resetAccountPassword(userId, next, password, token);
        return { ok: true, message: "已重置 " + userId + " 的密码并撤销其全部会话；对方下次登录必须改密" };
      },
      onDone: () => {
        resetNewRef.current = "";
        resetConfirmRef.current = "";
        setResetNew("");
        setResetConfirm("");
        load();
        onChanged?.();
      },
    });
  };

  const generateResetLink = () => {
    void run("reset-link", async () => {
      const result = await issueResetLink(userId);
      if (result.kind === "error") {
        setResetLink(null);
        setError(result.statusText);
        return;
      }
      setResetLink(result);
    });
  };

  const toggleAccount = () => {
    if (!detail) return;
    const disabled = detail.account.status === "disabled";
    writer.open({
      kind: disabled ? "account_enable" : "account_disable",
      target: userId,
      params: {},
      title: disabled ? "确认启用登录账号" : "确认停用登录账号",
      description: disabled
        ? "启用后该用户可重新登录；之前被停用级联停用的密钥不会自动恢复。"
        : "停用后该用户现有会话立即失效、不能登录，名下非服务账号密钥会同步停用。",
      confirmLabel: disabled ? "确认启用" : "确认停用",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        if (disabled) {
          const account = await enableAccount(userId, token);
          return {
            ok: true,
            message: "已启用账号 " + userId + "（当前状态：" + (account.status === "active" ? "已激活" : "待激活") + "）",
          };
        }
        await disableAccount(userId, token);
        return { ok: true, message: "已停用账号 " + userId + "，其全部会话已撤销" };
      },
      onDone: () => {
        load();
        onChanged?.();
      },
    });
  };

  const revokeAll = () => {
    setConfirm({
      title: "踢出全部会话",
      description: "该账号当前所有登录会话立即失效，用户需要重新登录。",
      action: async () => {
        await revokeAllAccountSessions(userId);
        load();
      },
    });
  };

  const title = "登录账号";
  if (!canRead) return null;

  const account = detail?.account ?? null;
  const sessions = detail?.sessions ?? [];
  const visibility = userAuthActionVisibility({ canRead, canWrite, account });

  return (
    <div className="glass mt-4 overflow-hidden rounded-card">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
        <div>
          <div className="text-[length:var(--text-section-title)] font-medium">{title}</div>
          <div className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">登录凭证与数据面用户按同一编号对齐；停用与密钥级联由认证存储同步到身份库。</div>
        </div>
        <div className="flex gap-1.5">
          <Button variant="ghost" size="sm" className="h-7 gap-1 px-2 text-[length:var(--text-section-title)]" onClick={() => load()} disabled={loading}>
            <RefreshCw className="size-3" /> 刷新
          </Button>
        </div>
      </div>

      {error ? <div className="mx-4.5 mt-3 rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive">{error}</div> : null}
      {inviteBox ? (
        <div className="mx-4.5 mt-3 rounded-ctl border border-primary/25 bg-primary/5 p-3 text-[length:var(--text-table)]">
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <b>{inviteBox.login_name} 的一次性邀请链接</b>
              <p className="mt-1 text-muted-foreground">链接只在此处显示，7 天内有效且只能使用一次，请复制发给对方；关闭或刷新页面后不再显示。</p>
              <code className="mt-2 block break-all rounded-md bg-white/70 px-2 py-1.5 text-[length:var(--text-table)]">{inviteBox.url}</code>
            </div>
            <div className="flex shrink-0 gap-1">
              <CopyButton text={inviteBox.url} />
              <Button type="button" size="sm" variant="ghost" className="h-7" onClick={() => setInviteBox(null)}>关闭</Button>
            </div>
          </div>
        </div>
      ) : null}
      {resetLink && resetLink.kind !== "error" ? (
        <div className="mx-4.5 mt-3 rounded-ctl border border-border bg-white/70 p-3 text-[length:var(--text-table)]">
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <p>{resetLink.statusText}</p>
              {resetLink.detail ? <p className="mt-1 text-muted-foreground">{resetLink.detail}</p> : null}
              {resetLink.expiresAt ? <p className="mt-1 text-muted-foreground">{resetLink.expiresAt} 过期</p> : null}
              {resetLink.hint ? <p className="mt-1 text-muted-foreground">{resetLink.hint}</p> : null}
              {resetLink.showLink && resetLink.link ? (
                <code id="auth-reset-link" className="mt-2 block break-all rounded-md bg-muted px-2 py-1.5 font-mono text-[length:var(--text-table)]">{window.location.origin + resetLink.link}</code>
              ) : null}
            </div>
            <div className="flex shrink-0 gap-1">
              {resetLink.showLink && resetLink.link ? <CopyButton text={window.location.origin + resetLink.link} /> : null}
              <Button type="button" size="sm" variant="ghost" className="h-7" onClick={() => setResetLink(null)}>关闭</Button>
            </div>
          </div>
        </div>
      ) : null}

      {loading ? (
        <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">正在读取登录账号…</div>
      ) : !account ? (
        <div className="flex flex-wrap items-center justify-between gap-3 px-4.5 py-4 text-[length:var(--text-table)]">
          <span className="text-muted-foreground">该用户还没有登录账号。开通后可用登录名与邀请链接激活登录。</span>
          {visibility.createAccount ? (
            <Button className="h-8 bg-primary" onClick={openCreate} disabled={busy === "create"}>开通登录账号</Button>
          ) : null}
        </div>
      ) : (
        <div className="space-y-4 px-4.5 py-4 text-[length:var(--text-table)]">
          <div className="grid gap-x-4 gap-y-2 sm:grid-cols-2 lg:grid-cols-4">
            <div><span className="text-muted-foreground">登录名：</span><span className="font-mono">{account.login_name}</span></div>
            <div><span className="text-muted-foreground">类型：</span>{KIND_LABEL[account.kind] ?? account.kind}</div>
            <div>
              <span className="text-muted-foreground">状态：</span>
              <span className={account.status === "active" ? "text-ok" : account.status === "disabled" ? "text-destructive" : "text-warn"}>
                {STATUS_LABEL[account.status] ?? account.status}
              </span>
            </div>
            <div>
              <span className="text-muted-foreground">角色：</span>
              {account.role ? (ROLE_LABELS[account.role] ?? account.role) : account.kind === "external" ? "由组织成员关系决定" : "—"}
            </div>
            <div><span className="text-muted-foreground">强制改密：</span>{account.must_change_password ? "是" : "否"}</div>
            <div><span className="text-muted-foreground">最近登录：</span>{fmt(account.last_login_at)}</div>
          </div>

          {canWrite ? (
            <div className="flex flex-wrap items-center gap-1.5">
              {visibility.changeRole ? (
                <Button size="sm" variant="outline" className="h-7 text-[length:var(--text-table)]" onClick={() => { setRoleValue(account.role ?? "internal_readonly"); setRoleOpen(true); }} disabled={busy !== null}>改角色</Button>
              ) : null}
              {visibility.resendInvite ? (
                <Button size="sm" variant="outline" className="h-7 text-[length:var(--text-table)]" onClick={reissueInvite} disabled={busy !== null}>
                  <UserPlus className="mr-1 size-3" /> 重发邀请
                </Button>
              ) : null}
              {visibility.resetPassword ? (
                <Button size="sm" variant="outline" className="h-7 text-[length:var(--text-table)]" onClick={openReset} disabled={busy !== null}>重置密码</Button>
              ) : null}
              {visibility.resetLink || visibility.resetLinkDisabled ? (
                <Button size="sm" variant="outline" className="h-7 text-[length:var(--text-table)]" onClick={generateResetLink} disabled={busy !== null || visibility.resetLinkDisabled}>
                  {busy === "reset-link" ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}生成重置链接
                </Button>
              ) : null}
              {visibility.toggleAccount ? (
                <Button size="sm" variant="outline" className="h-7 text-[length:var(--text-table)]" onClick={toggleAccount} disabled={busy !== null}>
                  {account.status === "disabled" ? "启用登录账号" : "停用登录账号"}
                </Button>
              ) : null}
              {visibility.resetLinkHint ? (
                <p className="w-full text-[length:var(--text-caption)] text-muted-foreground">{visibility.resetLinkHint}</p>
              ) : null}
            </div>
          ) : null}

          <div>
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="font-medium">登录会话（{sessions.length}）</span>
              {visibility.revokeSessions && sessions.length > 0 ? (
                <Button size="sm" variant="ghost" className="h-7 text-[length:var(--text-table)] text-warn" onClick={revokeAll} disabled={busy !== null}>踢出全部会话</Button>
              ) : null}
            </div>
            {sessions.length === 0 ? (
              <p className="text-faint">当前没有有效会话</p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-[length:var(--text-table)]">
                  <thead className="text-muted-foreground">
                    <tr className="border-b border-border/60">
                      <th className="py-1.5 pr-3 font-normal">创建时间</th>
                      <th className="py-1.5 pr-3 font-normal">最近活动</th>
                      <th className="py-1.5 pr-3 font-normal">来源地址</th>
                      <th className="py-1.5 pr-3 font-normal">客户端</th>
                      <th className="py-1.5 font-normal" />
                    </tr>
                  </thead>
                  <tbody>
                    {sessions.map((session) => (
                      <tr key={session.id} className="border-b border-border/40 last:border-0">
                        <td className="py-1.5 pr-3">{fmtUnix(session.created_at)}</td>
                        <td className="py-1.5 pr-3">{fmtUnix(session.last_seen_at)}</td>
                        <td className="py-1.5 pr-3 font-mono">{session.source_ip ?? "—"}</td>
                        <td className="max-w-[280px] truncate py-1.5 pr-3 text-muted-foreground" title={session.user_agent ?? ""}>{session.user_agent ?? "—"}</td>
                        <td className="py-1.5 text-right">
                          {session.is_current ? <span className="mr-2 text-primary">当前会话</span> : null}
                          {visibility.revokeSessions ? (
                            <Button
                              size="sm"
                              variant="ghost"
                              className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn"
                              disabled={busy !== null}
                              onClick={() => {
                                setConfirm({
                                  title: "踢出该会话",
                                  description: "该会话立即失效，用户需要重新登录。",
                                  action: async () => {
                                    await revokeAccountSession(userId, session.id);
                                    load();
                                  },
                                });
                              }}
                            >
                              踢出
                            </Button>
                          ) : null}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>开通登录账号</DialogTitle>
            <DialogDescription>按当前用户编号创建登录凭证并生成一次性邀请链接；类型、展示名默认取用户资料。</DialogDescription>
          </DialogHeader>
          <div className="grid gap-3 text-[length:var(--text-table)] sm:grid-cols-2">
            <label className="space-y-1 sm:col-span-2">
              登录名
              <Input id="auth-create-login" value={createLogin} onChange={(e) => setCreateLogin(e.target.value)} placeholder="例如 zhangsan 或邮箱" />
            </label>
            <label className="space-y-1 sm:col-span-2">
              展示名（可选）
              <Input id="auth-create-display" value={createDisplay} onChange={(e) => setCreateDisplay(e.target.value)} />
            </label>
            {userKind !== "external" ? (
              <label className="space-y-1 sm:col-span-2">
                平台角色
                <select
                  id="auth-create-role"
                  value={createRole}
                  onChange={(e) => setCreateRole(e.target.value)}
                  className="h-9 w-full rounded-ctl border border-border bg-white/80 px-2 text-[length:var(--text-control)]"
                >
                  {INTERNAL_ROLE_OPTIONS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
              </label>
            ) : (
              <p className="text-muted-foreground sm:col-span-2">外部账号不设平台角色；组织角色来自组织成员关系。</p>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>取消</Button>
            <Button className="bg-primary" onClick={submitCreate} disabled={!createLogin.trim() || busy === "create"}>
              {busy === "create" ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}创建并生成邀请
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={roleOpen} onOpenChange={setRoleOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>修改平台角色</DialogTitle>
            <DialogDescription>角色修改后该账号现有会话全部失效，需要重新登录。</DialogDescription>
          </DialogHeader>
          <div className="space-y-1 text-[length:var(--text-table)]">
            角色
            <select
              id="auth-role"
              value={roleValue}
              onChange={(e) => setRoleValue(e.target.value)}
              className="h-9 w-full rounded-ctl border border-border bg-white/80 px-2 text-[length:var(--text-control)]"
            >
              {INTERNAL_ROLE_OPTIONS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
            </select>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setRoleOpen(false)}>取消</Button>
            <Button className="bg-primary" onClick={submitRole} disabled={busy === "role"}>确认修改</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <ActionConfirmDialog
        {...writer.dialogProps}
        extra={
          writer.spec?.kind === "account_reset_password" ? (
            <div className="space-y-2 text-[length:var(--text-table)]">
              <label className="block space-y-1">
                临时新密码（至少 12 位）
                <Input
                  id="auth-reset-new"
                  type="password"
                  value={resetNew}
                  onChange={(e) => {
                    resetNewRef.current = e.target.value;
                    setResetNew(e.target.value);
                  }}
                />
              </label>
              <label className="block space-y-1">
                确认临时新密码
                <Input
                  id="auth-reset-confirm"
                  type="password"
                  value={resetConfirm}
                  onChange={(e) => {
                    resetConfirmRef.current = e.target.value;
                    setResetConfirm(e.target.value);
                  }}
                />
              </label>
            </div>
          ) : undefined
        }
        extraDisabled={writer.spec?.kind === "account_reset_password" && (!resetNew || resetNew !== resetConfirm)}
      />

      <Dialog open={confirm !== null} onOpenChange={(open) => { if (!open) setConfirm(null); }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{confirm?.title}</DialogTitle>
            <DialogDescription>{confirm?.description}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirm(null)}>取消</Button>
            <Button
              className="bg-primary"
              disabled={busy !== null}
              onClick={() => {
                if (!confirm) return;
                const action = confirm.action;
                void run("confirm", async () => {
                  await action();
                  setConfirm(null);
                });
              }}
            >
              {busy === "confirm" ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}确认
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
