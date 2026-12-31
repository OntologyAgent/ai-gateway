import { useEffect, useState } from "react";
import { LogOut, ShieldCheck } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { changePassword, getSession, logout, type Session } from "@/lib/auth";
import { listSessions, revokeOtherSessions, revokeSession, type SessionRow } from "@/lib/accounts";
import { usePermissions } from "@/lib/permissions";
import { ROLE_LABELS } from "@/lib/permissions";
import {
  SsoApiError,
  consumeSsoCallbackNotice,
  getSsoIdentities,
  getSsoProviders,
  identityLastLoginText,
  identityProviderLabel,
  ssoBindMessage,
  startSsoBind,
  unbindSsoIdentity,
  type ExternalIdentity,
  type SsoProvider,
} from "@/lib/sso";

function fmtUnix(ts: number): string {
  const d = new Date(ts * 1000);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

export function Security({ forceOnly = false, onPasswordChanged }: { forceOnly?: boolean; onPasswordChanged?: () => void }) {
  const permissions = usePermissions();
  const [session, setSession] = useState<Session | null>(null);
  const [sessions, setSessions] = useState<SessionRow[]>([]);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [sessionBusy, setSessionBusy] = useState(false);
  const [identities, setIdentities] = useState<ExternalIdentity[]>([]);
  const [ssoProviders, setSsoProviders] = useState<SsoProvider[]>([]);
  const [ssoLoading, setSsoLoading] = useState(false);
  const [ssoLoadError, setSsoLoadError] = useState<string | null>(null);
  const [ssoError, setSsoError] = useState<string | null>(null);
  const [ssoNotice, setSsoNotice] = useState<string | null>(null);
  const [ssoBusy, setSsoBusy] = useState<string | null>(null);

  async function refreshSso() {
    setSsoLoading(true);
    setSsoLoadError(null);
    try {
      setIdentities(await getSsoIdentities());
    } catch (e) {
      setIdentities([]);
      setSsoLoadError(e instanceof Error ? e.message : "读取外部身份失败");
    } finally {
      setSsoLoading(false);
    }
  }

  async function startBind(providerId: string) {
    if (ssoBusy) return;
    setSsoBusy(providerId);
    setSsoError(null);
    setSsoNotice(null);
    try {
      const result = await startSsoBind(providerId);
      window.location.assign(result.authorization_url);
    } catch (e) {
      setSsoError(
        e instanceof SsoApiError && e.code
          ? ssoBindMessage(e.code)
          : e instanceof Error
            ? e.message
            : "发起绑定失败，请稍后重试",
      );
      setSsoBusy(null);
    }
  }

  async function unbind(providerId: string) {
    if (ssoBusy) return;
    setSsoBusy(providerId);
    setSsoError(null);
    setSsoNotice(null);
    try {
      await unbindSsoIdentity(providerId);
      setSsoNotice("外部身份已解绑。");
      await refreshSso();
    } catch (e) {
      setSsoError(
        e instanceof SsoApiError && e.code
          ? ssoBindMessage(e.code)
          : e instanceof Error
            ? e.message
            : "解绑失败，请稍后重试",
      );
    } finally {
      setSsoBusy(null);
    }
  }

  async function refresh() {
    try {
      const s = await getSession();
      setSession(s);
      setSessions(s ? await listSessions() : []);
    } catch (e) {
      setError(e instanceof Error ? e.message : "加载会话失败");
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  useEffect(() => {
    if (forceOnly) return;
    const notice = consumeSsoCallbackNotice(window.location.search, "security");
    if (notice.message) {
      if (notice.tone === "ok") setSsoNotice(notice.message);
      else setSsoError(notice.message);
    }
    if (notice.cleanSearch !== window.location.search) {
      window.history.replaceState(
        window.history.state,
        "",
        `${window.location.pathname}${notice.cleanSearch}${window.location.hash}`,
      );
    }
    void refreshSso();
    getSsoProviders()
      .then(setSsoProviders)
      .catch(() => setSsoProviders([]));
  }, [forceOnly]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy || !current || !next) return;
    if (next !== confirm) {
      setError("两次输入的新密码不一致");
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    const result = await changePassword(current, next);
    setBusy(false);
    if (result.ok) {
      setCurrent("");
      setNext("");
      setConfirm("");
      setNotice("密码已修改");
      await refresh();
      onPasswordChanged?.();
    } else {
      setError(result.error);
    }
  }

  async function revokeOne(row: SessionRow) {
    setSessionBusy(true);
    setError(null);
    try {
      await revokeSession(row.id);
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "踢出会话失败");
    } finally {
      setSessionBusy(false);
    }
  }

  async function revokeOthers() {
    setSessionBusy(true);
    setError(null);
    try {
      await revokeOtherSessions();
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "退出其他会话失败");
    } finally {
      setSessionBusy(false);
    }
  }

  const form = (
    <form onSubmit={submit} className="space-y-3">
      <div>
        <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="current-password">当前密码</label>
        <input
          id="current-password"
          type="password"
          autoComplete="current-password"
          value={current}
          onChange={(e) => setCurrent(e.target.value)}
          className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
        />
      </div>
      <div>
        <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="new-password">新密码</label>
        <input
          id="new-password"
          type="password"
          autoComplete="new-password"
          value={next}
          onChange={(e) => setNext(e.target.value)}
          placeholder="至少 12 个字符"
          className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
        />
      </div>
      <div>
        <label className="mb-1 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="confirm-new-password">确认新密码</label>
        <input
          id="confirm-new-password"
          type="password"
          autoComplete="new-password"
          value={confirm}
          onChange={(e) => setConfirm(e.target.value)}
          className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
        />
      </div>
      {error ? <div className="text-[length:var(--text-table)] text-destructive">{error}</div> : null}
      {notice ? <div className="text-[length:var(--text-table)] text-ok">{notice}</div> : null}
      <Button type="submit" disabled={busy || !current || !next || !confirm} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
        {busy ? "保存中…" : "修改密码"}
      </Button>
    </form>
  );

  if (forceOnly) {
    return (
      <div className="relative z-1 grid min-h-dvh place-items-center px-6">
        <div className="glass w-full max-w-[400px] rounded-card p-5">
          <div className="mb-4 flex items-center gap-2">
            <ShieldCheck className="size-4 text-primary" />
            <h1 className="text-[16px] font-semibold">请先修改密码</h1>
          </div>
          <p className="mb-4 text-[length:var(--text-section-title)] text-muted-foreground">
            当前账号被要求先设置新密码才能继续使用控制台{ session?.account?.login_name ? `（${session.account.login_name}）` : ""}。
          </p>
          {form}
          <button
            type="button"
            onClick={async () => {
              await logout();
              window.location.reload();
            }}
            className="mt-3 flex w-full items-center justify-center gap-1.5 text-[length:var(--text-table)] text-faint hover:text-muted-foreground"
          >
            <LogOut className="size-3.5" /> 退出登录
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-[length:var(--text-page-title)] font-semibold">安全设置</h1>
        <p className="mt-1 text-[length:var(--text-section-title)] text-muted-foreground">修改自己的登录密码，查看并管理当前账号的登录会话。</p>
        {session?.account ? (
          <div className="mt-3 inline-flex flex-wrap items-center gap-2 rounded-ctl border border-border bg-white/60 px-3 py-1.5 text-[length:var(--text-section-title)]">
            <span className="text-muted-foreground">当前账号</span>
            <b>{session.account.display_name || session.account.login_name}</b>
            {session.account.display_name && session.account.display_name !== session.account.login_name ? (
              <span className="text-muted-foreground">{session.account.login_name}</span>
            ) : null}
            <span className="rounded-chip border border-border/70 px-1.5 text-[length:var(--text-caption)] text-muted-foreground">
              {session.account.kind === "external" ? "外部账号" : "内部账号"}
            </span>
            {permissions.role ? (
              <span className="rounded-chip border border-border/70 px-1.5 text-[length:var(--text-caption)] text-muted-foreground">
                {ROLE_LABELS[permissions.role] ?? permissions.role}
              </span>
            ) : null}
          </div>
        ) : null}
        {permissions.actions.length === 0 ? (
          <div className="mt-3 rounded-ctl border border-warn/40 bg-warn/5 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
            当前账号暂无管理功能权限，请联系平台超管分配角色；你仍可以在这里修改密码或退出登录。
          </div>
        ) : null}
      </div>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,380px)_minmax(0,1fr)]">
        <div className="glass rounded-card p-4">
          <h2 className="mb-3 text-[length:var(--text-body)] font-semibold">修改密码</h2>
          {session?.via === "sso" ? (
            <p className="text-[length:var(--text-section-title)] text-muted-foreground" data-testid="sso-password-note">
              当前会话由单点登录（SSO）创建，密码由身份提供商管理；如需修改密码，请前往身份提供商处操作。
            </p>
          ) : (
            form
          )}
        </div>

        <div className="glass overflow-hidden rounded-card">
          <div className="flex items-center justify-between gap-3 px-4 py-3">
            <div>
              <h2 className="text-[length:var(--text-body)] font-semibold">我的登录会话</h2>
              <p className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">同一账号的已登录设备；默认只保留 1 个会话，新登录会挤掉旧会话；踢出后下一请求即失效。</p>
            </div>
            <Button type="button" size="sm" variant="ghost" disabled={sessionBusy || sessions.length <= 1} onClick={() => void revokeOthers()} className="h-8 text-[length:var(--text-section-title)]">
              退出其他会话
            </Button>
          </div>
          <div className="overflow-x-auto">
              <table className="w-full min-w-[620px] border-collapse text-left text-[length:var(--text-section-title)]">
                <thead className="bg-white/45 text-[length:var(--text-table)] text-muted-foreground">
                  <tr>
                    <th className="px-3 py-2 font-medium">来源 IP</th>
                    <th className="px-3 py-2 font-medium">浏览器 / 客户端</th>
                    <th className="px-3 py-2 font-medium">最近活动</th>
                    <th className="px-3 py-2 font-medium">到期</th>
                    <th className="px-3 py-2 font-medium">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {sessions.map((s) => (
                    <tr key={s.id} className="border-t border-border/60">
                      <td className="px-3 py-2.5">{s.source_ip || "—"}</td>
                      <td className="max-w-[220px] truncate px-3 py-2.5 text-muted-foreground" title={s.user_agent ?? ""}>{s.user_agent || "—"}</td>
                      <td className="px-3 py-2.5 text-muted-foreground">{fmtUnix(s.last_seen_at)}</td>
                      <td className="px-3 py-2.5 text-muted-foreground">{fmtUnix(s.expires_at)}</td>
                      <td className="px-3 py-2.5">
                        {s.is_current ? (
                          <span className="text-[length:var(--text-table)] text-ok">当前会话</span>
                        ) : (
                          <Button type="button" size="sm" variant="ghost" disabled={sessionBusy} onClick={() => void revokeOne(s)} className="h-7 px-2 text-[length:var(--text-table)]">
                            踢出
                          </Button>
                        )}
                      </td>
                    </tr>
                  ))}
                  {sessions.length === 0 ? (
                    <tr><td colSpan={5} className="px-3 py-6 text-center text-muted-foreground">暂无其他活动会话</td></tr>
                  ) : null}
                </tbody>
              </table>
          </div>
        </div>
      </div>

      {!forceOnly ? (
        <div className="glass mt-5 overflow-hidden rounded-card">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-3">
            <div>
              <h2 className="text-[length:var(--text-body)] font-semibold">企业单点登录</h2>
              <p className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">
                查看和管理当前账号的外部身份绑定；账号必须至少保留一种登录方式，最后一个外部身份不能解绑。
              </p>
            </div>
          </div>
          <div className="space-y-3 px-4 py-4 text-[length:var(--text-table)]">
            {ssoError ? <div className="rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-destructive">{ssoError}</div> : null}
            {ssoNotice ? <div className="rounded-ctl border border-ok/30 bg-ok/5 px-3 py-2 text-ok">{ssoNotice}</div> : null}

            {ssoLoading ? (
              <div className="text-muted-foreground">正在读取外部身份…</div>
            ) : ssoLoadError ? (
              <div className="flex flex-wrap items-center gap-2 text-destructive">
                <span>读取外部身份失败：{ssoLoadError}</span>
                <Button type="button" size="sm" variant="outline" className="h-7" onClick={() => void refreshSso()}>重试</Button>
              </div>
            ) : identities.length === 0 ? (
              <div className="text-muted-foreground">尚未绑定外部身份，可从下方选择已配置的登录方式绑定。</div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[680px] border-collapse text-left text-[length:var(--text-section-title)]">
                  <thead className="bg-white/45 text-[length:var(--text-table)] text-muted-foreground">
                    <tr>
                      <th className="px-3 py-2 font-medium">提供商</th>
                      <th className="px-3 py-2 font-medium">提供商邮箱</th>
                      <th className="px-3 py-2 font-medium">绑定时间</th>
                      <th className="px-3 py-2 font-medium">最近登录</th>
                      <th className="px-3 py-2 font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {identities.map((identity) => (
                      <tr key={`${identity.provider}:${identity.external_subject}`} className="border-t border-border/60">
                        <td className="px-3 py-2.5">
                          {identityProviderLabel(identity.provider, ssoProviders)}
                        </td>
                        <td className="px-3 py-2.5 text-muted-foreground">{identity.email_at_provider || "—"}</td>
                        <td className="px-3 py-2.5 text-muted-foreground">{identity.created_at || "—"}</td>
                        <td className="px-3 py-2.5 text-muted-foreground">{identityLastLoginText(identity)}</td>
                        <td className="px-3 py-2.5">
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={ssoBusy !== null}
                            onClick={() => void unbind(identity.provider)}
                            className="h-7 px-2 text-[length:var(--text-table)]"
                          >
                            {ssoBusy === identity.provider ? "处理中…" : "解绑"}
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {ssoProviders.filter((provider) => !identities.some((item) => item.provider === provider.provider_id)).length > 0 ? (
              <div>
                <div className="mb-1.5 font-medium">绑定其他登录方式</div>
                <div className="flex flex-wrap gap-2">
                  {ssoProviders
                    .filter((provider) => !identities.some((item) => item.provider === provider.provider_id))
                    .map((provider) => (
                      <Button
                        key={provider.provider_id}
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={ssoBusy !== null}
                        onClick={() => void startBind(provider.provider_id)}
                        className="h-8"
                      >
                        {ssoBusy === provider.provider_id ? "跳转中…" : `绑定${identityProviderLabel(provider.provider_id, ssoProviders)}`}
                      </Button>
                    ))}
                </div>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}
