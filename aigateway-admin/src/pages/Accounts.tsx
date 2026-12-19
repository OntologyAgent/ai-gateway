import { useEffect, useState } from "react";
import { Copy, Loader2, Plus, RefreshCw, UserPlus, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  createAccount, disableAccount, enableAccount, inviteAccount, listAccounts, resetAccountPassword, setAccountRole,
  type AccountRow,
} from "@/lib/accounts";
import { useCan } from "@/lib/permissions";
import { INTERNAL_ROLE_OPTIONS, ROLE_LABELS } from "@/lib/permissions";

function fmt(ts: string | null): string {
  if (!ts) return "—";
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? ts : d.toLocaleString();
}

const STATUS_LABEL: Record<string, string> = { invited: "待激活", active: "已激活", disabled: "已停用" };
const KIND_LABEL: Record<string, string> = { internal: "内部", external: "外部" };

export function Accounts() {
  const can = useCan();
  const canWrite = can("account.write");
  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [loginName, setLoginName] = useState("");
  const [kind, setKind] = useState("internal");
  const [role, setRole] = useState("internal_readonly");
  const [displayName, setDisplayName] = useState("");
  const [creating, setCreating] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [inviteBox, setInviteBox] = useState<{ login_name: string; url: string } | null>(null);
  const [copied, setCopied] = useState(false);
  const [reset, setReset] = useState<{ id: string; login_name: string; adminPassword: string; newPassword: string; confirm: string; error: string | null; busy: boolean } | null>(null);
  const [roleEdit, setRoleEdit] = useState<{ id: string; login_name: string; role: string; error: string | null; busy: boolean } | null>(null);

  async function load() {
    setLoading(true);
    setError(null);
    try {
      setAccounts(await listAccounts());
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载账号失败");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, []);

  async function submitCreate(e: React.FormEvent) {
    e.preventDefault();
    if (!loginName.trim() || creating) return;
    setCreating(true);
    setError(null);
    try {
      const res = await createAccount({ login_name: loginName.trim(), kind, display_name: displayName.trim(), role: kind === "internal" ? role : undefined });
      if (res.invite) setInviteBox({ login_name: res.account.login_name, url: window.location.origin + res.invite.link });
      setLoginName("");
      setDisplayName("");
      await load();
    } catch (e2) {
      setError(e2 instanceof Error ? e2.message : "创建账号失败");
    } finally {
      setCreating(false);
    }
  }

  async function doInvite(row: AccountRow) {
    setBusyId(row.id);
    setError(null);
    try {
      const res = await inviteAccount(row.id);
      setInviteBox({ login_name: row.login_name, url: window.location.origin + res.invite.link });
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "重发邀请失败");
    } finally {
      setBusyId(null);
    }
  }

  async function toggle(row: AccountRow) {
    setBusyId(row.id);
    setError(null);
    try {
      if (row.status === "disabled") await enableAccount(row.id);
      else await disableAccount(row.id);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusyId(null);
    }
  }

  async function copyInvite() {
    if (!inviteBox) return;
    try {
      await navigator.clipboard.writeText(inviteBox.url);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  }

  async function submitRole(e: React.FormEvent) {
    e.preventDefault();
    if (!roleEdit || roleEdit.busy) return;
    setRoleEdit({ ...roleEdit, busy: true, error: null });
    try {
      await setAccountRole(roleEdit.id, roleEdit.role);
      setRoleEdit(null);
      await load();
    } catch (e2) {
      setRoleEdit({ ...roleEdit, busy: false, error: e2 instanceof Error ? e2.message : "修改角色失败" });
    }
  }

  async function submitReset(e: React.FormEvent) {
    e.preventDefault();
    if (!reset || reset.busy) return;
    if (reset.newPassword !== reset.confirm) {
      setReset({ ...reset, error: "两次输入的临时密码不一致" });
      return;
    }
    setReset({ ...reset, busy: true, error: null });
    try {
      await resetAccountPassword(reset.id, reset.newPassword, reset.adminPassword);
      setReset(null);
      await load();
    } catch (e2) {
      setReset({ ...reset, busy: false, error: e2 instanceof Error ? e2.message : "重置密码失败" });
    }
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[length:var(--text-page-title)] font-semibold">账号管理</h1>
          <p className="mt-1 text-[length:var(--text-section-title)] text-muted-foreground">创建内部 / 外部账号，发送一次性邀请链接，由本人设置密码激活。</p>
        </div>
        <Button variant="ghost" size="sm" onClick={() => void load()} className="h-8 gap-1.5 text-[length:var(--text-section-title)]">
          <RefreshCw className="size-3.5" /> 刷新
        </Button>
      </div>

      {inviteBox ? (
        <div className="rounded-card border border-primary/25 bg-primary/5 p-4 text-[length:var(--text-section-title)]">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <b>{inviteBox.login_name} 的一次性邀请链接</b>
              <p className="mt-1 text-muted-foreground">链接只在此处显示，7 天内有效且只能使用一次，请复制发给对方。</p>
              <code className="mt-2 block break-all rounded-md bg-white/70 px-2 py-1.5 text-[length:var(--text-table)]">{inviteBox.url}</code>
            </div>
            <button type="button" onClick={() => setInviteBox(null)} className="rounded-md p-1 text-faint hover:bg-foreground/5">
              <X className="size-4" />
            </button>
          </div>
          <Button type="button" size="sm" onClick={() => void copyInvite()} className="mt-2 h-8 gap-1.5 rounded-ctl text-[length:var(--text-section-title)]">
            <Copy className="size-3.5" /> {copied ? "已复制" : "复制链接"}
          </Button>
        </div>
      ) : null}

      {canWrite ? (
      <form onSubmit={submitCreate} className="glass rounded-card p-4">
        <h2 className="mb-3 text-[length:var(--text-body)] font-semibold">新建账号</h2>
        <div className="grid gap-3 md:grid-cols-[1.2fr_0.8fr_1fr_1.2fr_auto]">
          <div>
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="new-login-name">登录名</label>
            <input
              id="new-login-name"
              value={loginName}
              onChange={(e) => setLoginName(e.target.value)}
              placeholder="例如 zhangsan 或邮箱"
              className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
            />
          </div>
          <div>
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="new-kind">类型</label>
            <select
              id="new-kind"
              value={kind}
              onChange={(e) => setKind(e.target.value)}
              className="h-9 w-full rounded-ctl border border-border bg-white/80 px-2 text-[length:var(--text-control)] outline-none"
            >
              <option value="internal">内部</option>
              <option value="external">外部</option>
            </select>
          </div>
          {kind === "internal" ? (
            <div>
              <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="new-role">角色</label>
              <select
                id="new-role"
                value={role}
                onChange={(e) => setRole(e.target.value)}
                className="h-9 w-full rounded-ctl border border-border bg-white/80 px-2 text-[length:var(--text-control)] outline-none"
              >
                {INTERNAL_ROLE_OPTIONS.map((item) => (
                  <option key={item.value} value={item.value}>{item.label}</option>
                ))}
              </select>
            </div>
          ) : null}
          <div>
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="new-display-name">展示名（可选）</label>
            <input
              id="new-display-name"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="显示在界面上的名字"
              className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
            />
          </div>
          <div className="flex items-end">
            <Button type="submit" disabled={creating || !loginName.trim()} className="h-9 gap-1.5 rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              {creating ? <Loader2 className="size-3.5 animate-spin" /> : <Plus className="size-3.5" />}
              创建并生成邀请
            </Button>
          </div>
        </div>
      </form>
      ) : null}

      {error ? <div className="rounded-ctl border border-[#c0392b]/30 bg-[#c0392b]/5 px-3 py-2 text-[length:var(--text-section-title)] text-[#c0392b]">{error}</div> : null}

      <div className="glass overflow-hidden rounded-card">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[860px] border-collapse text-left text-[length:var(--text-section-title)]">
            <thead className="bg-white/45 text-[length:var(--text-table)] text-muted-foreground">
              <tr>
                <th className="px-3 py-2 font-medium">登录名</th>
                <th className="px-3 py-2 font-medium">展示名</th>
                <th className="px-3 py-2 font-medium">类型</th>
                <th className="px-3 py-2 font-medium">角色</th>
                <th className="px-3 py-2 font-medium">状态</th>
                <th className="px-3 py-2 font-medium">强制改密</th>
                <th className="px-3 py-2 font-medium">最近登录</th>
                <th className="px-3 py-2 font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              {accounts.map((row) => (
                <tr key={row.id} className="border-t border-border/60 align-top">
                  <td className="px-3 py-2.5 font-medium">{row.login_name}</td>
                  <td className="px-3 py-2.5 text-muted-foreground">{row.display_name || "—"}</td>
                  <td className="px-3 py-2.5">{KIND_LABEL[row.kind] ?? row.kind}</td>
                  <td className="px-3 py-2.5 text-muted-foreground">
                    {row.role ? (ROLE_LABELS[row.role] ?? row.role) : row.kind === "external" ? "外部账号（未绑定）" : "—"}
                  </td>
                  <td className="px-3 py-2.5">
                    <span className={row.status === "active" ? "text-[#1e6b45]" : row.status === "disabled" ? "text-[#c0392b]" : "text-[#a9762a]"}>
                      {STATUS_LABEL[row.status] ?? row.status}
                    </span>
                  </td>
                  <td className="px-3 py-2.5">{row.must_change_password ? "是" : "否"}</td>
                  <td className="px-3 py-2.5 text-muted-foreground">{fmt(row.last_login_at)}</td>
                  <td className="px-3 py-2.5">
                    <div className="flex flex-wrap gap-1.5">
                      {canWrite && row.kind === "internal" ? (
                        <Button type="button" size="sm" variant="ghost" onClick={() => setRoleEdit({ id: row.id, login_name: row.login_name, role: row.role ?? "internal_readonly", error: null, busy: false })} className="h-7 px-2 text-[length:var(--text-table)]">
                          改角色
                        </Button>
                      ) : null}
                      {canWrite && (row.status === "invited" || row.status === "disabled") ? (
                        <Button type="button" size="sm" variant="ghost" disabled={busyId === row.id} onClick={() => void doInvite(row)} className="h-7 gap-1 px-2 text-[length:var(--text-table)]">
                          <UserPlus className="size-3" /> 重发邀请
                        </Button>
                      ) : null}
                      {canWrite && row.status === "active" && (
                        <Button
                          type="button" size="sm" variant="ghost" disabled={busyId === row.id} onClick={() => setReset({ id: row.id, login_name: row.login_name, adminPassword: "", newPassword: "", confirm: "", error: null, busy: false })}
                          className="h-7 px-2 text-[length:var(--text-table)]"
                        >
                          重置密码
                        </Button>
                      )}
                      {canWrite ? (
                        <Button type="button" size="sm" variant="ghost" disabled={busyId === row.id} onClick={() => void toggle(row)} className="h-7 px-2 text-[length:var(--text-table)]">
                          {row.status === "disabled" ? "启用" : "停用"}
                        </Button>
                      ) : null}
                    </div>
                  </td>
                </tr>
              ))}
              {!loading && accounts.length === 0 ? (
                <tr><td colSpan={8} className="px-3 py-8 text-center text-muted-foreground">还没有账号，先创建一个并生成邀请链接。</td></tr>
              ) : null}
              {loading ? (
                <tr><td colSpan={8} className="px-3 py-8 text-center text-muted-foreground">加载中…</td></tr>
              ) : null}
            </tbody>
          </table>
        </div>
      </div>

      {reset ? (
        <div className="fixed inset-0 z-50 grid place-items-center bg-black/25 p-4">
          <form onSubmit={submitReset} className="glass w-full max-w-[400px] rounded-card p-5">
            <h2 className="text-[length:var(--text-dialog-title)] font-semibold">重置 {reset.login_name} 的密码</h2>
            <p className="mt-1 mb-3 text-[length:var(--text-section-title)] text-muted-foreground">重置后对方下次登录必须先改密，且现有会话全部失效。</p>
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="reset-admin-password">你的当前密码（必填，用于再认证）</label>
            <input
              id="reset-admin-password"
              type="password"
              value={reset.adminPassword}
              onChange={(e) => setReset({ ...reset, adminPassword: e.target.value })}
              placeholder="输入你当前登录账号的密码"
              className="mb-2 h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none"
            />
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="reset-new-password">临时新密码</label>
            <input
              id="reset-new-password"
              type="password"
              value={reset.newPassword}
              onChange={(e) => setReset({ ...reset, newPassword: e.target.value })}
              className="mb-2 h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none"
            />
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="reset-confirm">确认临时新密码</label>
            <input
              id="reset-confirm"
              type="password"
              value={reset.confirm}
              onChange={(e) => setReset({ ...reset, confirm: e.target.value })}
              className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none"
            />
            {reset.error ? <div className="mt-2 text-[length:var(--text-table)] text-[#c0392b]">{reset.error}</div> : null}
            <div className="mt-4 flex justify-end gap-2">
              <Button type="button" variant="ghost" size="sm" onClick={() => setReset(null)} className="h-8 text-[length:var(--text-section-title)]">取消</Button>
              <Button type="submit" size="sm" disabled={reset.busy || !reset.adminPassword || !reset.newPassword} className="h-8 rounded-ctl text-[length:var(--text-section-title)]">
                {reset.busy ? <Loader2 className="size-3.5 animate-spin" /> : null} 确认重置
              </Button>
            </div>
          </form>
        </div>
      ) : null}

      {roleEdit ? (
        <div className="fixed inset-0 z-50 grid place-items-center bg-black/25 p-4">
          <form onSubmit={submitRole} className="glass w-full max-w-[380px] rounded-card p-5">
            <h2 className="text-[length:var(--text-dialog-title)] font-semibold">修改 {roleEdit.login_name} 的角色</h2>
            <p className="mt-1 mb-3 text-[length:var(--text-section-title)] text-muted-foreground">角色修改后该账号现有会话全部失效，需要重新登录。</p>
            <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="edit-role">角色</label>
            <select
              id="edit-role"
              value={roleEdit.role}
              onChange={(e) => setRoleEdit({ ...roleEdit, role: e.target.value })}
              className="mb-2 h-9 w-full rounded-ctl border border-border bg-white/80 px-2 text-[length:var(--text-control)] outline-none"
            >
              {INTERNAL_ROLE_OPTIONS.map((item) => (
                <option key={item.value} value={item.value}>{item.label}</option>
              ))}
            </select>
            {roleEdit.error ? <div className="mt-2 text-[length:var(--text-table)] text-[#c0392b]">{roleEdit.error}</div> : null}
            <div className="mt-4 flex justify-end gap-2">
              <Button type="button" variant="ghost" size="sm" onClick={() => setRoleEdit(null)} className="h-8 text-[length:var(--text-section-title)]">取消</Button>
              <Button type="submit" size="sm" disabled={roleEdit.busy} className="h-8 rounded-ctl text-[length:var(--text-section-title)]">
                {roleEdit.busy ? <Loader2 className="size-3.5 animate-spin" /> : null} 确认修改
              </Button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}
