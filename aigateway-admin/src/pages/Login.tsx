import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Eye, EyeOff, Loader2, LockKeyhole, ShieldCheck, UserRound } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { forgotPassword, getRegisterInfo, loginWithPassword } from "@/lib/auth";
import {
  consumeSsoCallbackNotice,
  getSsoProviders,
  identityProviderLabel,
  startSsoLogin,
  type SsoProvider,
} from "@/lib/sso";

export function Login({ onSuccess }: { onSuccess: () => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [forgot, setForgot] = useState(false);
  const [forgotLogin, setForgotLogin] = useState("");
  const [forgotMessage, setForgotMessage] = useState<string | null>(null);
  const [registerEnabled, setRegisterEnabled] = useState(false);
  const [ssoProviders, setSsoProviders] = useState<SsoProvider[]>([]);
  const [ssoError, setSsoError] = useState<string | null>(null);
  const [ssoBusy, setSsoBusy] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const notice = consumeSsoCallbackNotice(window.location.search, "login");
    if (notice.message) setSsoError(notice.message);
    if (notice.cleanSearch !== window.location.search) {
      window.history.replaceState(
        window.history.state,
        "",
        `${window.location.pathname}${notice.cleanSearch}${window.location.hash}`,
      );
    }
    getSsoProviders()
      .then((providers) => {
        if (alive) setSsoProviders(providers);
      })
      .catch(() => {
        if (alive) setSsoProviders([]);
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let alive = true;
    getRegisterInfo()
      .then((info) => {
        if (alive) setRegisterEnabled(Boolean(info.enabled));
      })
      .catch(() => {
        if (alive) setRegisterEnabled(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  async function startSso(providerId: string) {
    if (ssoBusy) return;
    setSsoBusy(providerId);
    setSsoError(null);
    try {
      const result = await startSsoLogin(providerId);
      window.location.assign(result.authorization_url);
    } catch (e) {
      setSsoError(e instanceof Error ? e.message : "发起 SSO 登录失败，请稍后重试");
      setSsoBusy(null);
    }
  }

  async function submitForgot(e: React.FormEvent) {
    e.preventDefault();
    if (!forgotLogin.trim() || busy) return;
    setBusy(true);
    setError(null);
    setForgotMessage(null);
    const result = await forgotPassword(forgotLogin.trim());
    setBusy(false);
    if (result.ok) setForgotMessage(result.message);
    else setError(result.error);
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!username || !password || busy) return;
    setBusy(true);
    setError(null);
    const result = await loginWithPassword(username, password);
    setBusy(false);
    if (result.ok) onSuccess();
    else setError(result.error);
  }

  return (
    <div className="relative z-1 grid min-h-dvh place-items-center px-6">
      <div className="w-full max-w-[380px]">
        <div className="mb-5 flex items-center gap-2.5">
          <div className="grid size-9 place-items-center rounded-xl bg-primary text-[length:var(--text-section-title)] font-extrabold text-primary-foreground shadow-[0_10px_22px_-14px_rgba(31,95,168,.9)]">
            AG
          </div>
          <div>
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">AiGateway</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">控制台</small>
          </div>
        </div>

        {ssoError ? (
          <div className="mb-3 rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive">
            {ssoError}
          </div>
        ) : null}

        {forgot ? (
          <form onSubmit={submitForgot} className="glass rounded-card p-5">
            <h1 className="text-[16px] font-semibold">找回密码</h1>
            <p className="mt-1 mb-4 text-[length:var(--text-section-title)] text-muted-foreground">输入外部账号的登录名（邮箱）。若账号在册，系统会向账号邮箱发送一次性重置链接；内部账号请联系管理员重置。</p>
            <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="forgot-login">登录名 / 邮箱</label>
            <input id="forgot-login" type="text" autoFocus autoComplete="username" value={forgotLogin} onChange={(e) => setForgotLogin(e.target.value)} className="mb-3 h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20" placeholder="例如 user@example.com" />
            {forgotMessage ? <div className="mb-2 text-[length:var(--text-table)] text-ok">{forgotMessage}</div> : null}
            {error ? <div className="mb-2 text-[length:var(--text-table)] text-destructive">{error}</div> : null}
            <Button type="submit" disabled={busy || !forgotLogin.trim()} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">{busy ? "提交中…" : "发送重置链接"}</Button>
            <button type="button" className="mt-3 w-full text-center text-[length:var(--text-table)] text-muted-foreground underline" onClick={() => { setForgot(false); setError(null); }}>返回登录</button>
          </form>
        ) : (
        <form onSubmit={submit} className="glass rounded-card p-5">
          <h1 className="text-[16px] font-semibold">登录</h1>
          <p className="mt-1 mb-4 text-[length:var(--text-section-title)] text-muted-foreground">使用你的管理面账号登录。</p>

          <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="username">
            登录名
          </label>
          <div className="mb-3 flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
            <UserRound className="size-3.5 text-faint" />
            <input
              id="username"
              type="text"
              autoFocus
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="h-9 flex-1 bg-transparent text-[length:var(--text-control)] outline-none placeholder:text-faint"
              placeholder="例如 zhangsan 或邮箱"
            />
          </div>

          <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="password">
            密码
          </label>
          <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
            <LockKeyhole className="size-3.5 shrink-0 text-faint" />
            <input
              id="password"
              type={showPassword ? "text" : "password"}
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="h-9 flex-1 bg-transparent text-[length:var(--text-control)] outline-none placeholder:text-faint"
              placeholder="至少 12 个字符"
            />
            <button
              type="button"
              aria-label={showPassword ? "隐藏密码" : "显示密码"}
              aria-pressed={showPassword}
              aria-controls="password"
              title={showPassword ? "隐藏密码" : "显示密码"}
              onClick={() => setShowPassword((visible) => !visible)}
              className="grid size-7 shrink-0 place-items-center rounded-md text-faint transition-colors hover:bg-foreground/5 hover:text-ink-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
            >
              {showPassword ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
            </button>
          </div>

          {error ? <div className="mt-2 text-[length:var(--text-table)] text-destructive">{error}</div> : null}

          <Button type="submit" disabled={busy || !username || !password} className="mt-4 h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
            {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
            {busy ? "登录中…" : "登录"}
          </Button>

          {ssoProviders.length > 0 ? (
            <div className="mt-4 border-t border-border/70 pt-3">
              <div className="mb-2 text-center text-[length:var(--text-caption)] text-faint">或使用企业单点登录</div>
              <div className="space-y-2">
                {ssoProviders.map((provider) => (
                  <Button
                    key={provider.provider_id}
                    type="button"
                    variant="outline"
                    disabled={ssoBusy !== null || busy}
                    onClick={() => void startSso(provider.provider_id)}
                    className="h-9 w-full rounded-ctl text-[length:var(--text-page-desc)]"
                  >
                    {ssoBusy === provider.provider_id ? (
                      <Loader2 animated={false} className="size-3.5 animate-spin" />
                    ) : (
                      <ShieldCheck className="size-3.5" />
                    )}
                    {ssoBusy === provider.provider_id
                      ? "跳转中…"
                      : `使用${identityProviderLabel(provider.provider_id, ssoProviders)}登录`}
                  </Button>
                ))}
              </div>
            </div>
          ) : null}
        </form>
        )}

        <p className="mt-4 text-center text-[length:var(--text-caption)] text-faint">
          个人账号由平台超管邀请创建；
          <button type="button" className="underline" onClick={() => { setForgot(true); setShowPassword(false); setError(null); setForgotMessage(null); setForgotLogin(username); }}>忘记密码？</button>
        </p>
        {registerEnabled ? (
          <p className="mt-2 text-center text-[length:var(--text-caption)] text-muted-foreground">
            还没有账号？
            <Link to="/register" className="ml-1 underline hover:text-primary">申请注册</Link>
          </p>
        ) : null}
      </div>
    </div>
  );
}
